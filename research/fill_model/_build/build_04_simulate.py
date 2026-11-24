"""Builds 04_simulator_validation.ipynb (Phase 4). Run: python3 build_04_simulate.py ../04_simulator_validation.ipynb"""

import json
import sys

cells = []


def md(s):
    cells.append({"cell_type": "markdown", "metadata": {}, "source": s.strip("\n")})


def code(s, tag=None):
    cells.append({"cell_type": "code", "metadata": {"tags": [tag]} if tag else {}, "execution_count": None,
                  "outputs": [], "source": s.strip("\n")})


md(r'''
# SIMP fill probability: validate against BMLL's simulator (notebook 04, Phase 4)

Runs **inside the BMLL Data Lab**, after notebooks 02 and 03 (same folder). **Run → Run All Cells**, then download
**`simp_fill_validation.zip`**.

**Why.** Every fill rate so far comes from real orders, and real orders cancel. 77–97 % of them within a minute.
Kaplan–Meier treats a cancel as "we stopped watching", which is right only if cancels carry no information. Fast
traders cancel *because* the market is about to move. SIMP's orders never cancel, so the only clean check is to
place orders that never cancel and watch what happens.

**How.** For each ticker-day, BMLL's simulator replays the real order book (`HistoricalActor` feeding a price-time
`PriceTimeMatchingEngine`), and a probe strategy posts small passive limit orders at book level 1, 2 or 3 at times
spread through the day. Each probe rests untouched for 300 s, then is cancelled. Its queue position is real: it
joins behind the orders already resting at its price, and the replayed aggressive orders reach it only after them.

**Compared, at 10 / 60 / 300 s, probe by probe:**

| Prediction | What it is |
|---|---|
| `km` | Kaplan–Meier P(full fill) of that ticker-day's real postings at the same side and level (notebook 02) |
| `naive` | the same postings' naive rate: what BMLL's `FillProbability` measures |
| `phase1` | SIMP's corrected Phase 1: naive × the per-level conversion, at 60 s |
| `surface_v1`, `surface_v2` | the notebook 03 surfaces, if present in `simp_fill_model/` |

Output: calibration (predicted vs simulated fill rate by bin), error by predictor and horizon, by name and level,
and the per-probe table. The probes are the simulator's outcomes for our own hypothetical orders, not market data.
''')

code(r'''
# ---- settings
WORK = "simp_fill_l3"              # notebook 02's folder (postings/ per ticker-day: the day statistics come from there)
MODEL_DIR = "simp_fill_model"      # notebook 03's folder (fill_surface_v*.parquet, optional)
OUT_DIR = "simp_fill_validation"
MAX_TICKER_DAYS = 24               # ticker-days to simulate, spread over names (one day each first)
PROBES_PER_DAY = 48                # probes per ticker-day, spread over 09:45-15:30 New York
LEVELS = (1, 2, 3)
SIZES = (100, 300, 1000)
REST_S = 300                       # each probe rests this long, then is cancelled
TAUS = (10, 60, 300)
STAY_UPLIFT = (4.1, 6.4, 6.2, 6.1, 5.6)   # SIMP's Phase 1 conversion
TICK_FALLBACK = [[0.0, 0.0001], [1.0, 0.01]]
SEED = 11
''')

code(r'''
# ---- imports and helpers
import json, math, shutil, sys, time as wall, traceback
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(OUT_DIR)
OUT.mkdir(exist_ok=True)
LOG: list[dict] = []
RNG = np.random.default_rng(SEED)


def note(kind, **kw):
    LOG.append({"kind": kind, "at": datetime.now(timezone.utc).isoformat(), **kw})
    print(kind, {k: (str(v)[:300]) for k, v in kw.items()})


def km_at(dur, ev, taus):
    if len(dur) == 0:
        return [float("nan")] * len(taus)
    d = np.sort(np.asarray(dur, float))
    te = np.sort(np.asarray(dur, float)[np.asarray(ev, bool)])
    if len(te) == 0:
        return [0.0] * len(taus)
    times, counts = np.unique(te, return_counts=True)
    surv = np.cumprod(1.0 - counts / (len(d) - np.searchsorted(d, times, side="left")))
    return [float(1.0 - (surv[k - 1] if (k := np.searchsorted(times, t, side="right")) > 0 else 1.0)) for t in taus]
''')

md("## 1. Which ticker-days, and their statistics from notebook 02")
code(r'''
files = sorted((Path(WORK) / "postings").rglob("*.parquet"))
by_name: dict[str, list[Path]] = {}
for f in files:
    by_name.setdefault(f.stem.split("_", 1)[1], []).append(f)
pick = []
k = 0
while len(pick) < MAX_TICKER_DAYS and any(by_name.values()):
    for name in sorted(by_name):
        if by_name[name] and len(pick) < MAX_TICKER_DAYS:
            pick.append(by_name[name].pop(RNG.integers(len(by_name[name]))))
note("ticker-days", files=len(files), picked=len(pick))

COLS = ["ticker", "mic", "date", "side", "level", "size0", "sec0", "dur_full_s", "event_full", "full_60s",
        "exec_same_hh_per_min", "spread_ticks"]


def day_stats(f):
    d = pd.read_parquet(f, columns=[c for c in COLS if c])
    d["level_b"] = d["level"].clip(1, 5).fillna(5).astype(int)
    d["hh"] = (d["sec0"] // 1800).clip(0, 12).astype(int)
    cells = {}
    for (sd, lv), g in d.groupby(["side", "level_b"]):
        km = km_at(g["dur_full_s"].to_numpy(float), g["event_full"].to_numpy(bool), TAUS)
        naive = {t: float(((g["dur_full_s"] <= t) & g["event_full"]).mean()) for t in TAUS}
        cells[(sd, lv)] = {"km": dict(zip(TAUS, km)), "naive": naive, "naive60": float(g["full_60s"].mean())}
    flow = d.groupby(["side", "hh"])["exec_same_hh_per_min"].mean().to_dict()
    size = d.groupby("side")["size0"].mean().to_dict()
    meta = d[["ticker", "mic", "date"]].iloc[0].to_dict()
    return meta, cells, flow, size
''')

md("## 2. The surfaces from notebook 03 (looked up at the nearest grid point, in log space for wide axes)")
code(r'''
SURFACES = {}
for p in sorted(Path(MODEL_DIR).glob("fill_surface_v*.parquet")) if Path(MODEL_DIR).exists() else []:
    s = pd.read_parquet(p)
    inputs = [c for c in s.columns if not c.startswith("p_")]
    SURFACES[p.stem.replace("fill_", "")] = (s.set_index(inputs).sort_index(), {c: np.sort(s[c].unique()) for c in inputs})
note("surfaces", found=list(SURFACES))


def snap(values, v):
    if isinstance(v, str):
        return v
    vals = values.astype(float)
    wide = vals.min() >= 0 and (vals.max() + 1) / (vals.min() + 1) > 10
    a, x = (np.log1p(vals), math.log1p(max(v, 0))) if wide else (vals, v)
    return values[int(np.argmin(np.abs(a - x)))]


def surface_p(name, feats, tau):
    tab, axes = SURFACES[name]
    key = tuple(snap(axes[c], feats[c]) for c in tab.index.names)
    return float(tab.loc[key, f"p_full_{tau}s"])
''')

md("## 3. The probe strategy, and one simulated day")
code(r'''
import bmll2 as b2
from bmll2 import Side
from bmll2.simulation import (HistoricalActor, MarketDataManager, PriceTimeMatchingEngine, StaticNetwork, Strategy,
                              TimeInForce, time)

_REFS = {}


def bigi_for(ticker, mic, day):
    if mic not in _REFS:
        _REFS[mic] = b2.ticker_references(mic)
    r = _REFS[mic]
    cols = [c for c in ("exchange_ticker", "bb_ticker") if c in r.columns]
    hit = r[np.logical_or.reduce([r[c].astype(str) == ticker for c in cols])]
    if "security_type" in hit.columns and (hit["security_type"] == "Common Stock").any():
        hit = hit[hit["security_type"] == "Common Stock"]
    bigis = hit["bigi"].dropna().astype(str).unique().tolist()
    if not bigis:
        raise LookupError(f"{ticker} not in ticker_references({mic})")
    if len(bigis) > 1:
        av = b2.available_market_data(bigis, day, day)
        bigis = av["bigi"].astype(str).unique().tolist() or bigis
    return bigis[0]


def ts_ns(day, sec_from_open):
    t = pd.Timestamp(f"{day} 09:30", tz="America/New_York") + pd.Timedelta(seconds=float(sec_from_open))
    return int(t.tz_convert("UTC").value)


class Probe(Strategy):
    """Posts one passive order at a time slot, leaves it alone for REST_S, then cancels what is left."""

    def __init__(self, sid, network, exchange, market_data):
        super().__init__(sid, network, exchange, market_data)
        self.exchange_ref = exchange
        self.rows = {}
        self._by_order = {}

    def place(self, slot):
        side = Side.bid if slot["side"] == "BID" else Side.ask
        book = self.exchange_ref.book.as_dict()
        levels = book.get(side, {})
        opp = book.get(Side.ask if side == Side.bid else Side.bid, {})
        prices = sorted(levels, reverse=(side == Side.bid))
        if len(prices) < slot["level"] or not opp:
            slot["skipped"] = "book too thin"
            self.rows[slot["slot"]] = slot
            return
        px = prices[slot["level"] - 1]
        slot["price"] = float(px)
        slot["queue_total"] = float(sum(sum(levels[p].values()) for p in prices[: slot["level"]]))
        best_opp = min(opp) if side == Side.bid else max(opp)
        slot["spread"] = float(abs(best_opp - prices[0]))
        order = self.create_limit_order(side=side, price=px, size=slot["size"], time_in_force=TimeInForce.GTC)
        slot.update({"order_id": str(order.order_id), "t0": time.now(), "filled": 0.0, "fills": []})
        self.rows[slot["slot"]] = slot
        self._by_order[str(order.order_id)] = slot["slot"]
        self.send_new_order(order)
        time.call_at(slot["t0"] + REST_S * 1_000_000_000, lambda o=order, s=slot: self.done(o, s))

    def done(self, order, slot):
        if slot["filled"] < slot["size"] and not slot.get("cancel_sent"):
            slot["cancel_sent"] = True
            try:
                self.send_cancel_order(order)
            except Exception as e:
                slot["cancel_error"] = repr(e)

    def order_filled(self, order, trade):
        s = self.rows.get(self._by_order.get(str(order.order_id)))
        if s is None:
            return
        q = getattr(trade, "size", None)
        if q is None and isinstance(trade, dict):
            q = trade.get("size")
        q = float(q) if q is not None else float(s["size"] - s["filled"])
        s["filled"] = min(s["filled"] + q, float(s["size"]))
        s["fills"].append(((time.now() - s["t0"]) / 1e9, q))

    def new_order_rejected(self, order, reason):
        s = self.rows.get(self._by_order.get(str(order.order_id)))
        if s is not None:
            s["rejected"] = str(reason)


def simulate_day(meta):
    ticker, mic, day = meta["ticker"], meta["mic"], meta["date"]
    time.reset()
    sec = b2.NormalisedSecurity.from_bigi(bigi_for(ticker, mic, day), day)
    rule = getattr(sec, "tick_rule", TICK_FALLBACK)
    rule = rule.rule if hasattr(rule, "rule") else rule
    exchange = PriceTimeMatchingEngine(f"{ticker}_{day}", rule)
    network = StaticNetwork()
    mdm = MarketDataManager(exchange, network)
    probe = Probe("SIMP_PROBE", network, exchange, mdm)
    HistoricalActor.from_normalised_security(sec, exchange)
    starts = np.linspace(15 * 60, 6 * 3600, PROBES_PER_DAY)  # 09:45 .. 15:30
    for n, s0 in enumerate(starts):
        slot = {"slot": n, "ticker": ticker, "mic": mic, "date": day, "sec0": float(s0),
                "side": "BID" if n % 2 == 0 else "ASK", "level": LEVELS[(n // 2) % len(LEVELS)],
                "size": SIZES[(n // (2 * len(LEVELS))) % len(SIZES)]}
        time.call_at(ts_ns(day, s0), lambda s=slot: probe.place(s))
    time.run()
    return list(probe.rows.values())
''')

md("## 4. Run, then compare")
code(r'''
PROBES = []
for n, f in enumerate(pick, 1):
    meta, cells, flow, size = day_stats(f)
    t0 = wall.time()
    try:
        rows = simulate_day(meta)
    except Exception as e:
        note("day FAILED", **meta, error=f"{type(e).__name__}: {e}", trace=traceback.format_exc()[-1500:])
        continue
    for r in rows:
        if "order_id" not in r:
            continue
        lv = min(r["level"], 5)
        c = cells.get((r["side"], lv))
        for tau in TAUS:
            r[f"sim_full_{tau}s"] = float(sum(q for t, q in r["fills"] if t <= tau)) >= r["size"] - 1e-9
            if c:
                r[f"km_{tau}s"], r[f"naive_{tau}s"] = c["km"][tau], c["naive"][tau]
        if c:
            r["phase1_60s"] = min(c["naive60"] * STAY_UPLIFT[lv - 1], 0.98)
        hh = int(min(max(r["sec0"] // 1800, 0), 12))
        per_min = float(flow.get((r["side"], hh), np.nan))
        feats = {"side": r["side"], "level": lv, "half_hour": hh, "size0": r["size"], "price": r["price"],
                 "size_rel": r["size"] / max(float(size.get(r["side"], 100.0)), 1.0),
                 "queue_ahead": r["queue_total"], "queue_total": r["queue_total"],
                 "queue_minutes": r["queue_total"] / max(per_min, 1.0) if np.isfinite(per_min) else 0.0,
                 "spread_ticks": max(r["spread"] / 0.01, 1.0), "exec_same_60s": per_min, "exec_same_hh_per_min": per_min,
                 "fp_naive_60s": c["naive60"] if c else 0.02}
        for name in SURFACES:
            try:
                for tau in TAUS:
                    r[f"{name}_{tau}s"] = surface_p(name, feats, tau)
            except Exception as e:
                r[f"{name}_error"] = repr(e)[:200]
        r["fills"] = json.dumps(r["fills"])
        PROBES.append(r)
    note("day", **meta, probes=sum(1 for r in rows if "order_id" in r), seconds=round(wall.time() - t0, 1))

P = pd.DataFrame(PROBES)
P.to_parquet(OUT / "probes.parquet", index=False)
note("probes", rows=len(P))
''')

code(r'''
PRED = ["km", "naive", "phase1", *SURFACES]
rows, calib = [], []
for name in PRED:
    for tau in TAUS:
        col = f"{name}_{tau}s"
        if col not in P or P[col].isna().all():
            continue
        d = P[[col, f"sim_full_{tau}s", "ticker", "level"]].dropna()
        y, p = d[f"sim_full_{tau}s"].astype(float).to_numpy(), d[col].to_numpy(float)
        bins = pd.qcut(pd.Series(p), 5, duplicates="drop")
        cal = pd.DataFrame({"p": p, "y": y, "bin": bins.astype(str)}).groupby("bin").agg(n=("y", "size"), predicted=("p", "mean"), simulated=("y", "mean")).reset_index()
        cal.insert(0, "predictor", name)
        cal.insert(1, "tau_s", tau)
        calib.append(cal)
        ece = float(np.average((cal["predicted"] - cal["simulated"]).abs(), weights=cal["n"]))
        rows.append({"predictor": name, "tau_s": tau, "probes": len(d), "simulated_rate": float(y.mean()),
                     "predicted_mean": float(p.mean()), "bias": float(p.mean() - y.mean()), "ece": ece,
                     "brier": float(np.mean((p - y) ** 2))})
SUMMARY = pd.DataFrame(rows)
SUMMARY.to_csv(OUT / "summary.csv", index=False)
if calib:
    pd.concat(calib).to_csv(OUT / "calibration.csv", index=False)
print(SUMMARY.round(3).to_string(index=False))

by = []
for (tk, lv), g in P.groupby(["ticker", "level"]):
    row = {"ticker": tk, "level": lv, "probes": len(g), "sim_full_60s": float(g["sim_full_60s"].mean())}
    for name in PRED:
        if f"{name}_60s" in g:
            row[f"{name}_60s"] = float(g[f"{name}_60s"].mean())
    by.append(row)
pd.DataFrame(by).to_csv(OUT / "by_name_level.csv", index=False)

verdict = {}
if len(SUMMARY):
    s60 = SUMMARY[SUMMARY["tau_s"] == 60].set_index("predictor")
    verdict = {"ece_60s": s60["ece"].to_dict(), "bias_60s": s60["bias"].to_dict(),
               "best_60s": s60["ece"].idxmin(),
               "km_vs_simulator_60s": float(s60.loc["km", "bias"]) if "km" in s60.index else None}
json.dump({"verdict": verdict, "probes": len(P), "ticker_days": len(pick), "rest_s": REST_S,
           "finished_at": datetime.now(timezone.utc).isoformat()}, open(OUT / "validation_summary.json", "w"), indent=1)
note("verdict", **verdict)
pd.DataFrame(LOG).to_csv(OUT / "run_log.csv", index=False)
shutil.rmtree(OUT / ".ipynb_checkpoints", ignore_errors=True)
zp = shutil.make_archive("simp_fill_validation", "zip", OUT)
print(f"\nDownload {zp} (file browser: right-click -> Download).")
''')

nb = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                                   "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}
for c in nb["cells"]:
    lines = c["source"].split("\n")
    c["source"] = [ln + "\n" for ln in lines[:-1]] + [lines[-1]]
json.dump(nb, open(sys.argv[1], "w"), indent=1)
print("cells:", len(cells))
