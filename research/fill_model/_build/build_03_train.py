"""Builds 03_train_fill_model.ipynb (v2). Reuses notebook 02's labeller and L3-access cells (by cell tag) so both
notebooks run the same code. Run: python3 build_03_train.py ../03_train_fill_model.ipynb"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NB02 = json.loads((HERE.parent / "02_label_postings_from_l3.ipynb").read_text())


def tagged(tag: str) -> str:
    for c in NB02["cells"]:
        if tag in (c.get("metadata", {}).get("tags") or []):
            return "".join(c["source"])
    raise KeyError(tag)


cells = []


def md(s):
    cells.append({"cell_type": "markdown", "metadata": {}, "source": s.strip("\n")})


def code(s, tag=None):
    cells.append({"cell_type": "code", "metadata": {"tags": [tag]} if tag else {}, "execution_count": None,
                  "outputs": [], "source": s.strip("\n")})


md(r'''
# SIMP fill probability: train the Phase 3 model (notebook 03, v2)

Runs **inside the BMLL Data Lab**, after notebook 02 has labelled the full plan (it reads
`simp_fill_l3/postings/`). **Run → Run All Cells**, then download **`simp_fill_model.zip`**. Expect 30–90 minutes.

**The model.** A discrete-time hazard model: for each posting and each time bin (0–1, 1–10, 10–60, 60–300 s) a
gradient-boosted classifier (scikit-learn `HistGradientBoostingClassifier`) predicts the chance the order
**completes** in that bin given it had not yet. Their product gives P(full fill by 1 / 10 / 60 / 300 s). Cancels,
modifies and the close are censoring. A second model does the same for the **first** fill.

**v2 inputs** are all things SIMP supplies from BMLL's daily and 30-minute metrics, and they are scale-free, so
the model carries over to names it never saw:

| Input | In the Lab (from L3) | In SIMP (from BMLL metrics) |
|---|---|---|
| `fp_naive_60s` | naive 60 s complete-fill rate of the name's own postings that day, by side and level | BMLL's daily `FillProbability` (the same definition, checked on the pilot) |
| `queue_minutes` | BMLL `size_ahead` ÷ executions per minute on that side in the half hour | depth on the best L levels ÷ `ExecutedVolume` per minute |
| `size_rel` | size ÷ the day's mean posted size on that side | size ÷ `InsertVolume / InsertCount` |
| `exec_same_hh_per_min` | executions per minute on the order's side in its half hour | 30-minute `ExecutedVolume` ÷ 30 |
| `spread_ticks`, `level`, `side`, `half_hour` | from the book | from BMLL / the order |

Constraints: P(fill) falls with book level and queue minutes, rises with flow and with the name's own fill rate.

**Checks:** out of time (the last date held out); out of name (6 folds of names: every name is predicted by a
model that never saw it); calibration against Kaplan–Meier per decile (ECE) and ranking (C-index). Two baselines: a
lookup table, and **Phase 1 as SIMP now runs it** (BMLL's naive rate × the per-level conversion). The model card
says whether v2 passes the ship test: by-name median ECE at 60 s ≤ 0.05, and better than both baselines.
''')

code(r'''
# ---- settings
WORK = "simp_fill_l3"               # notebook 02's folder (postings/ inside)
OUT_DIR = "simp_fill_model"
EDGES = [0, 1, 10, 60, 300]         # hazard bins (s); P(full by 1/10/60/300 s)
TAUS = (1, 10, 60, 300)
TICK = 0.01
CAP_PER_TICKER_DAY = 8_000          # postings sampled per ticker-day (ticker-days weigh equally)
TEST_DATES = None                   # out-of-time test dates; None = the last date in the data
NAME_FOLDS = 6                      # out-of-name folds (names grouped)
SHIP_ECE = 0.05                     # ship test: by-name median ECE at 60 s
STAY_UPLIFT = (4.1, 6.4, 6.2, 6.1, 5.6)   # SIMP's current Phase 1 conversion (simp/execution/fill_prob.py)
QUEUE_CHECK = []                    # e.g. [("AAPL", "XNAS", "2026-03-11")]; the pilot already settled this
TRY_BMLL_METRICS = True             # BMLL daily FillProbability via bmll.time_series (its own quota, not the Data API)
SEED = 7
''')

code(r'''
# ---- imports and helpers
import hashlib, itertools, json, math, os, shutil, sys, time, traceback
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingClassifier

OUT = Path(OUT_DIR)
OUT.mkdir(exist_ok=True)
LOG: list[dict] = []
SESSION_S, NS = 23_400, 1_000_000_000
RNG = np.random.default_rng(SEED)


def note(kind, **kw):
    LOG.append({"kind": kind, "at": datetime.now(timezone.utc).isoformat(), **kw})
    print(kind, {k: (str(v)[:300]) for k, v in kw.items()})


class step:
    def __init__(self, name):
        self.name = name

    def __enter__(self):
        self.t = time.time()
        return self

    def __exit__(self, et, e, tb):
        if et is None:
            note(f"OK {self.name}", seconds=round(time.time() - self.t, 1))
        else:
            note(f"FAILED {self.name}", error=f"{et.__name__}: {e}", trace="".join(traceback.format_exception(et, e, tb))[-1500:])
        return True
''')

code(tagged("labeller"), tag="labeller")

md("## 1. Training data (with each name-day's own naive fill rate, the BMLL-style anchor)")
code(r'''
FEATURES = ["side_bid", "level", "log_size_rel", "log_queue_minutes", "spread_ticks", "log_exec_hh", "hour", "fp_anchor"]
MONO = [0, -1, 0, -1, 0, 1, 0, 1, 0]  # hazard per bin; same order as FEATURES + ["bin"]
NEED = ["ticker", "mic", "date", "side", "size0", "queue_ahead", "bmll_size_ahead", "level", "spread_ticks",
        "exec_same_hh_per_min", "exec_same_60s", "sec0", "dur_full_s", "event_full", "dur_first_s", "event_first",
        "full_60s", "label_version"]

files = sorted((Path(WORK) / "postings").rglob("*.parquet"))
parts, skipped, uplift_rows = [], [], []
for f in files:
    d = pd.read_parquet(f)
    if "exec_same_hh_per_min" not in d.columns:
        skipped.append(f.name)  # labelled by notebook 02 v1: run the new notebook 02 to relabel it
        continue
    d = d[[c for c in NEED if c in d.columns]].copy()
    d["level_b"] = d["level"].clip(1, 5).fillna(5).astype(int)
    # the anchor: naive 60 s complete-fill rate of this name-day's postings, by side and level (BMLL's definition)
    d["fp_anchor"] = d.groupby(["side", "level_b"])["full_60s"].transform("mean")
    d["mean_size_day"] = d.groupby("side")["size0"].transform("mean")
    for (sd, lv), g in d.groupby(["side", "level_b"]):
        uplift_rows.append({"ticker": d["ticker"].iloc[0], "date": d["date"].iloc[0], "side": sd, "level": lv,
                            "n": len(g), "naive_full_60s": g["full_60s"].mean(),
                            "km_full_60s": km_at(g["dur_full_s"].to_numpy(float), g["event_full"].to_numpy(bool), [60])[0]})
    if len(d) > CAP_PER_TICKER_DAY:
        d = d.iloc[RNG.choice(len(d), CAP_PER_TICKER_DAY, replace=False)]
    d["w"] = 1.0 / len(d)  # each ticker-day weighs the same
    parts.append(d)
DATA = pd.concat(parts, ignore_index=True)
DATA["w"] *= len(DATA) / DATA["w"].sum()
DATA["size_b"] = pd.cut(DATA["size0"], [0, 100, 500, 2000, np.inf], labels=["<=100", "100-500", "500-2k", ">2k"]).astype(str)
DATA["half_hour"] = (DATA["sec0"] // 1800).clip(0, 12).astype(int)
note("training data", files=len(files), used=len(parts), skipped_old_version=len(skipped), postings=len(DATA),
     tickers=DATA["ticker"].nunique(), dates=DATA["date"].nunique())
med_spread = float(DATA["spread_ticks"].median())

# the naive -> stays conversion SIMP uses in Phase 1, re-measured on all the data
UP = pd.DataFrame(uplift_rows)
UP.to_csv(OUT / "stay_uplift_cells.csv", index=False)
uplift = {int(lv): float(np.average(g["km_full_60s"], weights=g["n"]) / max(np.average(g["naive_full_60s"], weights=g["n"]), 1e-9))
          for lv, g in UP.groupby("level")}
json.dump({"by_level": uplift, "current_simp": dict(enumerate(STAY_UPLIFT, 1)), "cells": len(UP)},
          open(OUT / "stay_uplift.json", "w"), indent=1)
note("stay uplift (KM stays / naive), by level", **{f"L{k}": round(v, 2) for k, v in uplift.items()})


def queue_total(df):
    q = df["bmll_size_ahead"] if "bmll_size_ahead" in df.columns else df["queue_ahead"]
    return q.fillna(df["queue_ahead"]).clip(lower=0)


def feats(df: pd.DataFrame) -> pd.DataFrame:
    X = pd.DataFrame(index=df.index)
    X["side_bid"] = (df["side"].astype(str) == "BID").astype(int)
    X["level"] = df["level"].clip(1, 6).fillna(6)
    X["log_size_rel"] = np.log(df["size0"].clip(lower=1e-6) / df["mean_size_day"].clip(lower=1e-6))
    per_min = df["exec_same_hh_per_min"].fillna(0).clip(lower=0)
    X["log_queue_minutes"] = np.log1p(queue_total(df) / per_min.clip(lower=1))
    X["spread_ticks"] = df["spread_ticks"].clip(1, 50).fillna(med_spread)
    X["log_exec_hh"] = np.log1p(per_min)
    X["hour"] = df["sec0"] / 3600.0
    X["fp_anchor"] = df["fp_anchor"].clip(0, 1)
    return X


def expand(df: pd.DataFrame, X: pd.DataFrame, target: str):
    """Discrete-time hazard rows: one per (posting, bin it was at risk in); censored inside a bin counts half."""
    dur = df[f"dur_{target}_s"].to_numpy(float)
    ev = df[f"event_{target}"].to_numpy(bool)
    base = df["w"].to_numpy(float)
    Xs, ys, ws = [], [], []
    for b, (lo, hi) in enumerate(zip(EDGES[:-1], EDGES[1:])):
        at_risk = dur >= lo
        y = ev & at_risk & (dur < hi)
        cens = ~ev & at_risk & (dur < hi)
        Xi = X[at_risk].copy()
        Xi["bin"] = b
        Xs.append(Xi)
        ys.append(y[at_risk].astype(int))
        ws.append((base * np.where(cens, 0.5, 1.0))[at_risk])
    return pd.concat(Xs, ignore_index=True), np.concatenate(ys), np.concatenate(ws)


def fit(df: pd.DataFrame, target: str = "full") -> HistGradientBoostingClassifier:
    Xe, y, w = expand(df, feats(df), target)
    m = HistGradientBoostingClassifier(max_iter=400, learning_rate=0.06, max_leaf_nodes=63, min_samples_leaf=200,
                                       l2_regularization=1.0, early_stopping=True, validation_fraction=0.1,
                                       n_iter_no_change=20, monotonic_cst=MONO, random_state=SEED)
    m.fit(Xe[FEATURES + ["bin"]], y, sample_weight=w)
    return m


def p_by_tau(m, X: pd.DataFrame) -> dict[int, np.ndarray]:
    S = np.ones(len(X))
    out = {}
    for b, hi in enumerate(EDGES[1:]):
        Xi = X.copy()
        Xi["bin"] = b
        S = S * (1.0 - m.predict_proba(Xi[FEATURES + ["bin"]])[:, 1])
        out[hi] = 1.0 - S
    return out
''')

md("## 2. Validation helpers and baselines")
code(r'''
def calibration(pred, dur, ev, tau=60, q=10):
    bins = pd.qcut(pd.Series(pred), q, duplicates="drop")
    rows = []
    for k, idx in pd.Series(np.arange(len(pred))).groupby(bins, observed=True):
        i = idx.to_numpy()
        rows.append({"bin": str(k), "n": len(i), "predicted": float(pred[i].mean()), "km": km_at(dur[i], ev[i], [tau])[0]})
    t = pd.DataFrame(rows)
    ece = float(np.average((t["predicted"] - t["km"]).abs(), weights=t["n"])) if len(t) else float("nan")
    return t, ece


def c_index(risk, dur, ev, n=4000):
    if len(risk) > n:
        i = RNG.choice(len(risk), n, replace=False)
        risk, dur, ev = risk[i], dur[i], ev[i]
    comparable = (dur[:, None] < dur[None, :]) & ev[:, None]
    conc = (risk[:, None] > risk[None, :]) & comparable
    ties = (risk[:, None] == risk[None, :]) & comparable
    return float((conc.sum() + 0.5 * ties.sum()) / max(comparable.sum(), 1))


def lookup_baseline(train, test, tau=60):
    keys = ["level_b", "side", "size_b", "half_hour"]
    tab = {k: km_at(g["dur_full_s"].to_numpy(float), g["event_full"].to_numpy(bool), [tau])[0]
           for k, g in train.groupby(keys) if len(g) >= 20}
    coarse = {k: km_at(g["dur_full_s"].to_numpy(float), g["event_full"].to_numpy(bool), [tau])[0]
              for k, g in train.groupby(["level_b", "side"])}
    return np.array([tab.get(tuple(r), coarse.get((r[0], r[1]), np.nan))
                     for r in test[keys].itertuples(index=False, name=None)], dtype=float)


def phase1_baseline(test):
    """What SIMP's bmll_empirical gives at 60 s: the name's naive rate x the per-level conversion, capped."""
    up = np.array(STAY_UPLIFT)[test["level_b"].to_numpy() - 1]
    return np.minimum(test["fp_anchor"].to_numpy() * up, 0.98)


def scores(pred, test, label, tau=60):
    dur, ev = test["dur_full_s"].to_numpy(float), test["event_full"].to_numpy(bool)
    out = {"split": label, "tau_s": tau, "postings": len(test), "km": km_at(dur, ev, [tau])[0],
           "pred_mean": float(np.nanmean(pred))}
    ok = np.isfinite(pred)
    cal, out["ece"] = calibration(pred[ok], dur[ok], ev[ok], tau)
    out["c_index"] = c_index(np.nan_to_num(pred), dur, ev)
    return out, cal
''')

md("## 3. Out of time, and out of name (every name predicted by a model that never saw it)")
code(r'''
RESULTS, BYNAME, SHIP = [], [], {}
TEST = TEST_DATES or [sorted(DATA["date"].unique())[-1]]
with step("out-of-time test"):
    tr, te = DATA[~DATA["date"].isin(TEST)], DATA[DATA["date"].isin(TEST)]
    if len(te) and len(tr):
        m = fit(tr)
        p = p_by_tau(m, feats(te))
        for name, pred in (("model", p[60]), ("lookup", lookup_baseline(tr, te)), ("phase1", phase1_baseline(te))):
            r, cal = scores(pred, te, f"out_of_time:{name}")
            RESULTS.append(r)
            if name == "model":
                cal.to_csv(OUT / "calibration_out_of_time.csv", index=False)
        print(pd.DataFrame(RESULTS).round(3).to_string(index=False))

with step("out-of-name folds"):
    names = np.array(sorted(DATA["ticker"].unique()))
    RNG.shuffle(names)
    folds = np.array_split(names, min(NAME_FOLDS, len(names)))
    oof = {k: np.full(len(DATA), np.nan) for k in ("model_10", "model_60", "model_300", "lookup", "phase1")}
    for k, fold in enumerate(folds):
        te_m = DATA["ticker"].isin(fold).to_numpy()
        tr, te = DATA[~te_m], DATA[te_m]
        m = fit(tr)
        p = p_by_tau(m, feats(te))
        oof["model_10"][te_m], oof["model_60"][te_m], oof["model_300"][te_m] = p[10], p[60], p[300]
        oof["lookup"][te_m] = lookup_baseline(tr, te)
        oof["phase1"][te_m] = phase1_baseline(te)
        note(f"fold {k + 1}/{len(folds)}", names=list(fold), iterations=int(m.n_iter_))
    for name, tau in (("model_60", 60), ("lookup", 60), ("phase1", 60), ("model_10", 10), ("model_300", 300)):
        r, cal = scores(oof[name], DATA, f"out_of_name:{name}", tau)
        RESULTS.append(r)
        if name == "model_60":
            cal.to_csv(OUT / "calibration_out_of_name.csv", index=False)
    for tk, g in DATA.groupby("ticker"):
        i = g.index.to_numpy()
        dur, ev = g["dur_full_s"].to_numpy(float), g["event_full"].to_numpy(bool)
        row = {"ticker": tk, "postings": len(g), "km_60s": km_at(dur, ev, [60])[0]}
        for name in ("model_60", "lookup", "phase1"):
            pred = oof[name][i]
            ok = np.isfinite(pred)
            ece = calibration(pred[ok], dur[ok], ev[ok], 60)[1] if ok.sum() > 50 else np.nan
            key = name.replace("_60", "")
            row[f"ece_{key}"], row[f"pred_{key}"] = ece, float(np.nanmean(pred))
        BYNAME.append(row)

VALID = pd.DataFrame(RESULTS)
VALID.to_csv(OUT / "validation.csv", index=False)
BN = pd.DataFrame(BYNAME)
BN.to_csv(OUT / "validation_by_name.csv", index=False)
print(VALID.round(3).to_string(index=False))
if len(BN):
    print(BN.round(3).sort_values("ece_model").to_string(index=False))
    med = {k: float(BN[f"ece_{k}"].median()) for k in ("model", "lookup", "phase1")}
    SHIP = {"median_name_ece_60s": med, "share_names_ece_le_threshold": float((BN["ece_model"] <= SHIP_ECE).mean()),
            "threshold": SHIP_ECE,
            "ship": bool(med["model"] <= SHIP_ECE and med["model"] <= med["lookup"] and med["model"] <= med["phase1"])}
    note("ship test", **SHIP)
''')

md("## 4. Final models on all data, and the surface for SIMP")
code(r'''
FINAL, FINAL_FIRST = None, None
with step("final models"):
    FINAL = fit(DATA, "full")
    FINAL_FIRST = fit(DATA, "first")

GRID = dict(
    side=["BID", "ASK"], level=[1, 2, 3, 4, 5], size_rel=[0.25, 1.0, 3.0, 10.0],
    queue_minutes=[0.0, 0.3, 1.0, 3.0, 10.0, 30.0], spread_ticks=[1, 2, 5, 15, 40],
    exec_same_hh_per_min=[100, 1000, 10000, 100000], half_hour=list(range(13)),
    fp_naive_60s=[0.005, 0.02, 0.05, 0.1, 0.2, 0.35],
)
with step("surface"):
    g = pd.DataFrame(list(itertools.product(*GRID.values())), columns=list(GRID))
    src = pd.DataFrame({
        "side": g["side"], "level": g["level"], "size0": g["size_rel"], "mean_size_day": 1.0,
        "bmll_size_ahead": g["queue_minutes"] * g["exec_same_hh_per_min"], "queue_ahead": 0.0,
        "exec_same_hh_per_min": g["exec_same_hh_per_min"], "spread_ticks": g["spread_ticks"],
        "sec0": g["half_hour"] * 1800 + 900, "fp_anchor": g["fp_naive_60s"]})
    X = feats(src)
    pf, pa = p_by_tau(FINAL, X), p_by_tau(FINAL_FIRST, X)
    for tau in TAUS:
        g[f"p_full_{tau}s"] = pf[tau].astype("float32")
        g[f"p_any_{tau}s"] = np.maximum(pa[tau], pf[tau]).astype("float32")
    g.to_parquet(OUT / "fill_surface_v2.parquet", index=False)
    g.sample(min(2000, len(g)), random_state=SEED).to_csv(OUT / "fill_surface_v2_sample.csv", index=False)
    SURFACE_SHA = hashlib.sha256((OUT / "fill_surface_v2.parquet").read_bytes()).hexdigest()
    note("surface", rows=len(g), sha256=SURFACE_SHA[:16])

with step("feature effects (one input varied around a typical touch posting at the front of the queue)"):
    touch = DATA[DATA["level_b"] == 1]
    base = (touch if len(touch) else DATA).median(numeric_only=True)
    base["level"], base["bmll_size_ahead"], base["queue_ahead"] = 1, 0, 0
    base["mean_size_day"] = base["size0"]
    per_min = max(float(base["exec_same_hh_per_min"]), 1.0)
    eff = []
    for f_, vals in {"queue_minutes": [0, 0.3, 1, 3, 10], "size_rel": [0.25, 1, 3, 10], "level": [1, 2, 3, 4, 5],
                     "exec_same_hh_per_min": [100, 1000, 10000, 100000], "spread_ticks": [1, 2, 5, 15],
                     "fp_anchor": [0.01, 0.05, 0.1, 0.2], "sec0": [300, 3600, 12000, 22500]}.items():
        for v in vals:
            row = {**base.to_dict(), "side": "BID"}
            if f_ == "queue_minutes":
                row["bmll_size_ahead"] = v * per_min
            elif f_ == "size_rel":
                row["size0"] = v * row["mean_size_day"]
            else:
                row[f_] = v
            eff.append({"feature": f_, "value": v, "p_full_60s": float(p_by_tau(FINAL, feats(pd.DataFrame([row])))[60][0])})
    EFF = pd.DataFrame(eff)
    EFF.to_csv(OUT / "feature_effects.csv", index=False)
    print(EFF.pivot_table(index="value", columns="feature", values="p_full_60s").round(3).to_string())
''')

md("## 5. (Optional) queue ahead vs BMLL's `size_ahead` on a few ticker-days")
code(tagged("l3_access"), tag="l3_access")
code(r'''
QROWS = []
for ticker, mic, day in QUEUE_CHECK:
    with step(f"queue check {ticker} {day}"):
        l3, meta = load_l3(ticker, mic, day)
        P, _ = label_postings(l3)
        del l3
        d = P[["level", "queue_ahead", "bmll_size_ahead"]].dropna()
        for lv, gq in d.groupby(d["level"].clip(1, 6)):
            diff = (gq["queue_ahead"] - gq["bmll_size_ahead"]).abs()
            QROWS.append({"ticker": ticker, "date": day, "level": int(lv), "n": len(gq),
                          "exact_share": float((diff < 0.5).mean()), "median_abs_diff": float(diff.median())})
if QROWS:
    pd.DataFrame(QROWS).to_csv(OUT / "queue_check.csv", index=False)
''')

md("## 6. BMLL's `FillProbability` against the empirical rates (optional; time-series service, not the Data API)")
code(r'''
with step("BMLL FillProbability definition check"):
    if not TRY_BMLL_METRICS:
        raise RuntimeError("skipped (TRY_BMLL_METRICS = False)")
    import bmll

    emp = UP.rename(columns={"naive_full_60s": "naive_full", "km_full_60s": "km_full"})
    tick = sorted(emp["ticker"].unique())
    mics = sorted(DATA["mic"].unique())
    d0, d1 = emp["date"].min(), emp["date"].max()
    ref = bmll.reference.query(start_date=d1, end_date=d1, object_type="Listing", MIC=mics, Ticker=tick)
    ref = ref.to_pandas() if hasattr(ref, "to_pandas") else ref
    if "IsPrimary" in ref.columns:
        ref = ref[ref["IsPrimary"].astype(bool)]
    idc = "ListingId" if "ListingId" in ref.columns else "ObjectId"
    lid = dict(zip(ref[idc].astype(int), ref["Ticker"].astype(str)))
    ts = bmll.time_series.query(start_date=d0, end_date=d1, metric=["FillProbability"], frequency="D",
                                object_ids=list(lid), object_type="Listing")
    ts = ts.to_pandas() if hasattr(ts, "to_pandas") else ts
    oc = "ListingId" if "ListingId" in ts.columns else "ObjectId"
    dc = next(c for c in ts.columns if c.lower() in ("date", "tradedate"))
    long = []
    for c in [c for c in ts.columns if str(c).startswith("FillProbability|")]:
        sfx = c.split("|", 1)[1]
        long.append(pd.DataFrame({"ticker": ts[oc].map(lid), "date": pd.to_datetime(ts[dc]).dt.strftime("%Y-%m-%d"),
                                  "side": "BID" if sfx.startswith("Bid") else "ASK", "level": int(sfx[-1]),
                                  "bmll": pd.to_numeric(ts[c], errors="coerce")}))
    bm = pd.concat(long)
    if bm["bmll"].max() > 1.5:
        bm["bmll"] /= 100.0
    FPCHK = emp.merge(bm, on=["ticker", "date", "side", "level"], how="inner")
    FPCHK.to_csv(OUT / "fp_definition_check.csv", index=False)
    mae = {k: float((FPCHK[k] - FPCHK["bmll"]).abs().mean()) for k in ("naive_full", "km_full")}
    by_level = {int(lv): float(np.average(g["km_full"], weights=g["n"]) / max(np.average(g["bmll"], weights=g["n"]), 1e-9))
                for lv, g in FPCHK.groupby("level")}
    json.dump({"rows": len(FPCHK), "mae": mae, "closest_definition": min(mae, key=mae.get),
               "uplift_km_over_bmll_by_level": by_level}, open(OUT / "fp_definition_verdict.json", "w"), indent=1)
    note("definition check", rows=len(FPCHK), mae=mae, uplift_vs_bmll=by_level)
''')

md("## 7. Model card and the zip")
code(r'''
card = {
    "name": "SIMP fill-probability surface v2",
    "created_at": datetime.now(timezone.utc).isoformat(),
    "model": "discrete-time hazard, HistGradientBoostingClassifier per bin index; full-fill and first-fill models",
    "bins_s": EDGES, "features": FEATURES, "monotonic_constraints": dict(zip(FEATURES + ["bin"], MONO)),
    "sklearn": sklearn.__version__, "python": sys.version.split()[0],
    "data": {"postings_used": int(len(DATA)), "tickers": sorted(DATA["ticker"].unique()),
             "dates": sorted(DATA["date"].unique()), "cap_per_ticker_day": CAP_PER_TICKER_DAY},
    "grid": {k: list(v) for k, v in GRID.items()},
    "surface_sha256": globals().get("SURFACE_SHA"),
    "serving": {"fp_naive_60s": "BMLL daily FillProbability|{Bid,Ask}{L} (naive)",
                "queue_minutes": "depth on the best L levels / executions per minute on the side",
                "size_rel": "size / (InsertVolume / InsertCount)", "exec_same_hh_per_min": "30-minute ExecutedVolume / 30"},
    "ship_test": SHIP,
    "stay_uplift_by_level": uplift,
    "validation": VALID.to_dict("records") if len(VALID) else [],
    "censoring_note": "Kaplan-Meier treats cancels as non-informative; fast-cancelling flow may make that optimistic. "
                      "Notebook 04 (the simulator, orders that never cancel) is the check.",
}
json.dump(card, open(OUT / "model_card.json", "w"), indent=1, default=str)
pd.DataFrame(LOG).to_csv(OUT / "run_log.csv", index=False)
shutil.rmtree(OUT / ".ipynb_checkpoints", ignore_errors=True)
zp = shutil.make_archive("simp_fill_model", "zip", OUT)
print(f"\nDownload {zp} (file browser: right-click -> Download).  Ship test passed: {SHIP.get('ship')}")
''')

nb = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                                   "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}
for c in nb["cells"]:
    lines = c["source"].split("\n")
    c["source"] = [ln + "\n" for ln in lines[:-1]] + [lines[-1]]
json.dump(nb, open(sys.argv[1], "w"), indent=1)
print("cells:", len(cells))
