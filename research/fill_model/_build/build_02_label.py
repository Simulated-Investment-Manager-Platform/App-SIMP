import json, sys

cells = []
def md(s): cells.append({"cell_type": "markdown", "metadata": {}, "source": s.strip("\n")})
def code(s, tag=None):
    c = {"cell_type": "code", "metadata": {"tags": [tag]} if tag else {}, "execution_count": None, "outputs": [], "source": s.strip("\n")}
    cells.append(c)

md(r'''
# SIMP fill probability: label passive orders from L3 (notebook 02)

Runs **inside the BMLL Data Lab** (upload, then **Run → Run All Cells**). For every limit order posted in
continuous trading on each ticker-day of the plan, it records:

- **what the book looked like when it was posted:** side, size, book level, queue ahead at its price,
  spread, depth at the touch, the last minute's executions on each side, and the last minute's mid move;
- **what happened to it:** first fill, complete fill and filled share at 1 / 10 / 60 / 300 s. A cancel or
  modify, or the 16:00 close, ends the observation without a fill (it is *censored*, not counted as a miss).

Data access is the Lab's own (`bmll2`: `ticker_references`, `NormalisedSecurity.from_bigi(...).market_data(feed="L3")`
`.incremental_book_L3()`). No Data API calls.

**What stays in the Lab and what comes back**

| Output | Where | In the zip? |
|---|---|---|
| per ticker-day: a training sample (≤ 8,000 postings), the day's statistics and its summary tables | `simp_fill_l3/l3_days/`, **and your BMLL storage `/simp_fill/l3_days/`** | no (notebooks 03 and 04 read them) |
| order-level labelled postings | only if `EXPORT_POSTINGS = True` | only if `EXPORT_POSTINGS = True` (default off) |
| fill-probability surface: ticker × day × side × level × size × half hour, with Kaplan–Meier P(full fill by 10/60/300 s) | `simp_fill_l3/surface.csv` | yes |
| levels 1–5 empirical 60 s fill rates, to compare with BMLL's `FillProbability` | `simp_fill_l3/bmll_check.csv` | yes |
| schema, row counts, timings, errors | `simp_fill_l3/` | yes |
| source of the simulator's example scripts (for the T3 validation notebook) | `simp_fill_l3/sim_examples/` | yes |

Interrupted, or the workspace was wiped? Run All again: it restores the finished ticker-days from your BMLL storage
and carries on with the rest (ticker-days from an older version of this notebook are labelled again). Ticker-days run `N_WORKERS` at a time. The pilot (8 names × 4 days) takes minutes; the full
plan (48 × 24) roughly 1–3 hours with 8 workers. When it finishes, download **`simp_fill_l3.zip`** (file browser,
right-click → Download).
''')

code(r'''
# ---- settings
PLAN_CSV = "fill_l3_plan.csv"        # upload the plan from `simp lab fill-sample-plan` next to this notebook;
                                     # without it the built-in pilot below is used
PILOT = [  # (ticker, mic, date): 8 names x 4 days, both venues, tick-constrained and wide names, one rebalance Friday
    (t, m, d)
    for t, m in [("AAPL", "XNAS"), ("MSFT", "XNAS"), ("COST", "XNAS"), ("BKNG", "XNAS"),
                 ("KO", "XNYS"), ("JPM", "XNYS"), ("AZO", "XNYS"), ("MTD", "XNYS")]
    for d in ["2026-03-20", "2026-03-11", "2026-02-18", "2026-01-14"]
]
TAUS = (1, 10, 60, 300)              # horizons (s); 60 s is BMLL's FillProbability horizon
TICK = 0.01
EXPORT_POSTINGS = False              # True: also put the order-level postings in the zip (check your licence first)
MAX_TICKER_DAYS = None               # e.g. 2 for a quick first run
N_WORKERS = 8                        # ticker-days processed in parallel (the Lab has 32 CPUs, 260 GB); 1 = one at a time
CAP_PER_TICKER_DAY = 8_000           # postings kept per ticker-day for training (notebook 03)
WORK = "simp_fill_l3"
LABEL_VERSION = 3                    # ticker-days labelled by an older version of this notebook are labelled again
REMOTE = "/simp_fill"                # folder in your BMLL *user* storage area: survives logouts and wiped workspaces
USE_REMOTE = True
''')

code(r'''
# ---- imports and helpers
import gc, inspect, json, math, os, shutil, sys, time, traceback
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(WORK)
OUT.mkdir(parents=True, exist_ok=True)
LOG: list[dict] = []
SESSION_S = 23_400  # 09:30-16:00 New York
NS = 1_000_000_000


def note(kind, **kw):
    LOG.append({"kind": kind, "at": datetime.now(timezone.utc).isoformat(), **kw})
    print(kind, {k: (str(v)[:300]) for k, v in kw.items()})
''')

md(r'''
## Persistent storage

The notebook's own disk is wiped after logging out or a period of inactivity (BMLL: "not recoverable after logging
out"). So every result is also saved to your BMLL **user** storage area under `REMOTE`, and restored from there when a
notebook starts. Notebooks 03 and 04 use the same folder.
''')
code(r'''
def _b2():
    import bmll2

    return bmll2


def remote_put(local, folder):
    """Copy a local file to REMOTE/folder in BMLL storage (no-op if USE_REMOTE is False)."""
    if not USE_REMOTE:
        return
    b2 = _b2()
    try:
        b2.create_folder(f"{REMOTE}/{folder}", ensure_exists=True)
    except Exception:
        pass
    b2.put_file(str(local), remote_dir=f"{REMOTE}/{folder}", remote_filename=Path(local).name)


def remote_names(folder):
    try:
        return [str(n).rstrip("/").split("/")[-1] for n in _b2().list_files(path=f"{REMOTE}/{folder}")]
    except Exception:
        return []


def remote_restore(folder, local_dir):
    """Copy every file of REMOTE/folder that the local disk lacks; returns how many were copied."""
    if not USE_REMOTE:
        return 0
    local_dir = Path(local_dir)
    local_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    for name in remote_names(folder):
        if name and not (local_dir / name).exists():
            _b2().get_file(f"{REMOTE}/{folder}/{name}", local_dir=str(local_dir), local_filename=name)
            n += 1
    return n


def sync_up(folder, local_dir):
    """Upload local files that REMOTE/folder lacks (e.g. after an upload error); returns how many."""
    if not USE_REMOTE:
        return 0
    have = set(remote_names(folder))
    n = 0
    for p in sorted(Path(local_dir).glob("*")):
        if p.is_file() and p.name not in have:
            remote_put(p, folder)
            n += 1
    return n
''', tag="storage")

md("## The labeller\n\nPure pandas/numpy on an `incremental_book_L3` frame. The next section tests it on hand-built data first.")
code(r'''
EMPTY_IDS = {"", "nan", "None", "<NA>", "NaN"}


def _ids(s: pd.Series) -> pd.Series:
    out = s.astype(str).str.strip()
    out = out.where(~out.isin(EMPTY_IDS), "")
    return out.str.replace(r"\.0$", "", regex=True)  # ids read as floats


def _bool(s: pd.Series) -> pd.Series:
    if s.dtype == bool:
        return s
    return s.astype(str).str.strip().str.lower().isin(["true", "1", "t", "yes"])


def _side(s: pd.Series) -> pd.Series:
    u = s.astype(str).str.strip().str.upper()
    return pd.Series(np.where(u.str.startswith("B"), "BID", np.where(u.str.startswith(("S", "A", "O")), "ASK", "?")), index=s.index)


def to_ny(ts: pd.Series) -> tuple[np.ndarray, np.ndarray]:
    """event timestamps -> (int64 ns since epoch UTC, seconds after 09:30 New York). Naive stamps are read as
    UTC or as New York time, whichever puts more events inside 09:30-16:00."""
    t = pd.to_datetime(ts)
    if t.dt.tz is None:
        cand = {"utc": t.dt.tz_localize("UTC").dt.tz_convert("America/New_York"),
                "ny": t.dt.tz_localize("America/New_York", ambiguous="NaT", nonexistent="NaT")}

        def share(x):
            h = x.dt.hour + x.dt.minute / 60
            return float(((h >= 9.5) & (h < 16)).mean())

        t = max(cand.values(), key=share)
    else:
        t = t.dt.tz_convert("America/New_York")
    ns = t.dt.tz_convert("UTC").dt.tz_localize(None).astype("int64").to_numpy()
    sec = (t - t.dt.normalize()).dt.total_seconds().to_numpy(dtype=float) - 9.5 * 3600
    return ns, sec


def km_at(dur: np.ndarray, ev: np.ndarray, taus) -> list[float]:
    """Kaplan-Meier P(event by tau) for each tau (censoring handled properly), O(n log n)."""
    if len(dur) == 0:
        return [float("nan")] * len(taus)
    d = np.sort(np.asarray(dur, dtype=float))
    te = np.sort(np.asarray(dur, dtype=float)[np.asarray(ev, dtype=bool)])
    if len(te) == 0:
        return [0.0] * len(taus)
    times, counts = np.unique(te, return_counts=True)
    at_risk = len(d) - np.searchsorted(d, times, side="left")
    surv = np.cumprod(1.0 - counts / at_risk)
    out = []
    for tau in taus:
        k = np.searchsorted(times, tau, side="right")
        out.append(float(1.0 - (surv[k - 1] if k > 0 else 1.0)))
    return out


REQUIRED = ["event_timestamp", "side", "price", "size", "order_id", "old_order_id", "lob_action",
            "old_price", "old_size", "order_executed", "execution_size"]


def label_postings(l3: pd.DataFrame, taus=TAUS, tick=TICK) -> tuple[pd.DataFrame, dict]:
    """One row per limit order inserted in continuous trading, with features at insertion and its outcome."""
    miss = [c for c in REQUIRED if c not in l3.columns]
    if miss:
        raise KeyError(f"incremental_book_L3 lacks {miss}; columns are {list(l3.columns)}")
    df = l3.reset_index(drop=True)
    act = df["lob_action"].astype(str).str.strip().str.upper()
    oid, old = _ids(df["order_id"]), _ids(df["old_order_id"])
    old = old.where(act != "INSERT", "")
    ns, sec = to_ny(df["event_timestamp"])
    price = pd.to_numeric(df["price"], errors="coerce").to_numpy()
    size = pd.to_numeric(df["size"], errors="coerce").fillna(0).to_numpy(dtype=float)
    oprice = pd.to_numeric(df["old_price"], errors="coerce").to_numpy()
    osize = pd.to_numeric(df["old_size"], errors="coerce").fillna(0).to_numpy(dtype=float)
    ex = _bool(df["order_executed"]).to_numpy()
    exsz = pd.to_numeric(df["execution_size"], errors="coerce").fillna(0).to_numpy(dtype=float)
    side = _side(df["side"]).to_numpy()
    row = np.arange(len(df))
    stats = {"rows": len(df), "actions": act.value_counts().to_dict(), "executions": int(ex.sum())}

    # 1. follow an order through id changes (an UPDATE may assign a new id): key = id at insertion
    ref = old.where(old != "", oid)
    chg = (act == "UPDATE") & (old != "") & (oid != "") & (old != oid)
    parent = dict(zip(oid[chg], old[chg]))
    key = ref.copy()
    for _ in range(64):
        m = key.isin(parent.keys())
        if not m.any():
            break
        key[m] = key[m].map(parent)
    stats["id_changes"] = int(chg.sum())

    # 2. queue ahead at insertion: running size per (side, price) from every book delta
    rp, rop = np.round(price, 6), np.round(oprice, 6)
    is_ins, is_rem = (act == "INSERT").to_numpy(), (act == "REMOVE").to_numpy()
    is_upd = act.isin(["UPDATE", "SKIP"]).to_numpy()
    sub_m = is_rem | is_upd
    sub_p = is_ins | is_upd
    deltas = pd.DataFrame({
        "row": np.concatenate([row[sub_m], row[sub_p]]),
        "o": np.concatenate([np.zeros(sub_m.sum()), np.ones(sub_p.sum())]),
        "side": np.concatenate([side[sub_m], side[sub_p]]),
        "px": np.concatenate([rop[sub_m], rp[sub_p]]),
        "d": np.concatenate([-osize[sub_m], size[sub_p]]),
        "ins": np.concatenate([np.zeros(sub_m.sum(), bool), is_ins[sub_p]]),
    }).sort_values(["row", "o"], kind="stable")
    deltas["level_after"] = deltas.groupby(["side", "px"], sort=False)["d"].cumsum()
    qa = deltas[deltas["ins"]].set_index("row")
    queue_ahead = (qa["level_after"] - qa["d"]).clip(lower=0)

    # 3. postings: inserts in continuous trading, at least a minute before the close
    ins = is_ins & (sec >= 0) & (sec < SESSION_S - 60) & (size > 0) & np.isfinite(price)
    P = pd.DataFrame({"key": key[ins].to_numpy(), "row0": row[ins], "t0": ns[ins], "sec0": sec[ins],
                      "side": side[ins], "price": price[ins], "size0": size[ins]})
    P["queue_ahead"] = queue_ahead.reindex(P["row0"]).to_numpy()
    if "price_level" in df.columns:
        P["level"] = pd.to_numeric(df["price_level"], errors="coerce").to_numpy()[ins]
    for c in ("size_ahead", "orders_ahead"):  # BMLL's own queue position, to check ours against
        if c in df.columns:
            P[f"bmll_{c}"] = pd.to_numeric(df[c], errors="coerce").to_numpy()[ins]
    best = {c: pd.to_numeric(df[c], errors="coerce").to_numpy() for c in
            ("best_bid_price", "best_ask_price", "best_bid_size", "best_ask_size") if c in df.columns}
    if "best_bid_price" in best and "best_ask_price" in best:
        bb, ba = best["best_bid_price"], best["best_ask_price"]
        P["spread_ticks"] = ((ba - bb) / tick)[ins]
        mid = (ba + bb) / 2
        ok = np.isfinite(mid)
        tm, mm = ns[ok], mid[ok]
        j = np.searchsorted(tm, P["t0"].to_numpy() - 60 * NS, side="right") - 1
        m_then = np.where(j >= 0, mm[np.clip(j, 0, None)], np.nan) if len(tm) else np.full(len(P), np.nan)
        m_now = mid[ins]
        sgn = np.where(P["side"].to_numpy() == "BID", 1.0, -1.0)
        P["mid_move_60s_bps"] = sgn * (m_now - m_then) / m_then * 1e4  # >0: price moved away from the order's side
    if "best_bid_size" in best and "best_ask_size" in best:
        same = np.where(side == "BID", best["best_bid_size"], best["best_ask_size"])
        opp = np.where(side == "BID", best["best_ask_size"], best["best_bid_size"])
        P["touch_same_size"], P["touch_opp_size"] = same[ins], opp[ins]
    # executions in the minute before posting, on each side (resting bids executed = buyers' queue depleted)
    for lab, s_ in (("bid", "BID"), ("ask", "ASK")):
        m = ex & (side == s_)
        tt, cv = ns[m], np.cumsum(exsz[m])
        t0 = P["t0"].to_numpy()
        hi = np.searchsorted(tt, t0, side="left")
        lo = np.searchsorted(tt, t0 - 60 * NS, side="left")
        tot = np.concatenate([[0.0], cv])
        P[f"exec_{lab}_60s"] = tot[hi] - tot[lo]
    # expected flow: executed volume per minute on each side in the posting's half hour (SIMP's 30-minute data)
    cont = (sec >= 0) & (sec < SESSION_S)
    hh = np.clip((sec // 1800).astype(int), 0, 12)
    rate = {s_: np.bincount(hh[ex & cont & (side == s_)], weights=exsz[ex & cont & (side == s_)], minlength=13) / 30.0
            for s_ in ("BID", "ASK")}
    hh0 = np.clip((P["sec0"].to_numpy() // 1800).astype(int), 0, 12)
    sb = P["side"].to_numpy() == "BID"
    P["exec_same_hh_per_min"] = np.where(sb, rate["BID"][hh0], rate["ASK"][hh0])
    P["exec_opp_hh_per_min"] = np.where(sb, rate["ASK"][hh0], rate["BID"][hh0])
    P["exec_same_60s"] = np.where(sb, P["exec_bid_60s"], P["exec_ask_60s"])
    P["exec_opp_60s"] = np.where(sb, P["exec_ask_60s"], P["exec_bid_60s"])
    P = P.drop(columns=["exec_bid_60s", "exec_ask_60s"])
    dup = P.duplicated("key", keep="first")
    stats["reused_ids_dropped"] = int(dup.sum())
    P = P[~dup].reset_index(drop=True)

    # 4. what happened to each posting
    E = pd.DataFrame({"key": key.to_numpy(), "row": row, "t": ns, "ex": ex, "exsz": exsz})[~is_ins]
    E = E[E["key"].isin(set(P["key"]))].merge(P[["key", "row0", "t0", "size0", "sec0"]], on="key")
    E = E[E["row"] > E["row0"]]
    t_break = E[~E["ex"]].groupby("key")["t"].min()  # cancel / modify: priority lost, observation ends
    X = E[E["ex"]].copy()
    X["t_break"] = X["key"].map(t_break)
    X = X[X["t_break"].isna() | (X["t"] <= X["t_break"])]
    close_ns = P["t0"] + ((SESSION_S - P["sec0"]) * NS).astype("int64")
    X["close"] = X["key"].map(dict(zip(P["key"], close_ns)))
    X = X[X["t"] < X["close"]].sort_values(["key", "row"])
    X["cum"] = X.groupby("key")["exsz"].cumsum()
    t_first = X.groupby("key")["t"].min()
    t_full = X[X["cum"] >= X["size0"] - 1e-9].groupby("key")["t"].min()
    k = P["key"]
    tb, tf, tfull = k.map(t_break).to_numpy(dtype=float), k.map(t_first).to_numpy(dtype=float), k.map(t_full).to_numpy(dtype=float)
    t0f, closef = P["t0"].to_numpy(dtype=float), close_ns.to_numpy(dtype=float)
    end_nofill = np.fmin(np.where(np.isnan(tb), np.inf, tb), closef)
    end = np.fmin(np.where(np.isnan(tfull), np.inf, tfull), end_nofill)
    P["dur_full_s"] = (end - t0f) / NS
    P["event_full"] = ~np.isnan(tfull) & (tfull <= end_nofill)
    P["dur_first_s"] = (np.fmin(np.where(np.isnan(tf), np.inf, tf), end_nofill) - t0f) / NS
    P["event_first"] = ~np.isnan(tf) & (tf <= end_nofill)
    P["ended_by"] = np.where(P["event_full"], "FILLED", np.where(np.isfinite(tb) & (tb <= closef), "CANCEL_OR_MODIFY", "CLOSE"))
    X["dt"] = (X["t"] - X["t0"]) / NS
    for tau in taus:
        f = X[X["dt"] <= tau].groupby("key")["exsz"].sum()
        filled = np.minimum(k.map(f).fillna(0).to_numpy(), P["size0"].to_numpy())
        P[f"frac_{tau}s"] = filled / P["size0"].to_numpy()
        P[f"full_{tau}s"] = P[f"frac_{tau}s"] >= 1 - 1e-9
        P[f"any_{tau}s"] = filled > 0
        P[f"cens_{tau}s"] = ~P[f"full_{tau}s"] & (P["dur_full_s"] < tau) & ~P["event_full"]
    stats.update({"postings": len(P), "full_60s": float(P["full_60s"].mean()) if len(P) else None,
                  "ended_by": P["ended_by"].value_counts().to_dict()})
    return P.drop(columns=["row0"]), stats
''', tag="labeller")

md("## Self-test on hand-built L3 (must pass before touching real data)")
code(r'''
def _l3(rows):
    cols = ["event_timestamp", "side", "price", "size", "order_id", "old_order_id", "lob_action", "old_price",
            "old_size", "order_executed", "execution_size", "price_level", "best_bid_price", "best_ask_price",
            "best_bid_size", "best_ask_size"]
    df = pd.DataFrame(rows, columns=cols)
    df["event_timestamp"] = pd.to_datetime("2026-03-11 14:00:00", utc=True) + pd.to_timedelta(df["event_timestamp"], unit="s")
    return df


# 10:00 New York = 14:00 UTC. A: 300 at the bid, 100 ahead (order Q), fills 200 @ +5 s and 100 @ +20 s.
# B: 100 at the bid, cancelled @ +30 s. C: ask 50, price modified @ +3 s (censored). D: id changes then fills.
T = _l3([
    [0.0, "BID", 10.00, 100, "Q", "", "INSERT", None, 0, False, 0, 1, 10.00, 10.01, 100, 50],
    [1.0, "BID", 10.00, 300, "A", "", "INSERT", None, 0, False, 0, 1, 10.00, 10.01, 400, 50],
    [1.5, "ASK", 10.01, 50, "C", "", "INSERT", None, 0, False, 0, 1, 10.00, 10.01, 400, 50],
    [2.0, "BID", 10.00, 100, "B", "", "INSERT", None, 0, False, 0, 1, 10.00, 10.01, 500, 50],
    [3.0, "BID", 10.00, 0, "", "Q", "REMOVE", 10.00, 100, True, 100, 0, 10.00, 10.01, 400, 50],
    [4.5, "ASK", 10.02, 50, "C", "C", "UPDATE", 10.01, 50, False, 0, 1, 10.00, 10.02, 400, 50],
    [6.0, "BID", 10.00, 100, "A", "A", "UPDATE", 10.00, 300, True, 200, 1, 10.00, 10.02, 200, 50],
    [7.0, "ASK", 10.03, 40, "D1", "", "INSERT", None, 0, False, 0, 2, 10.00, 10.02, 200, 50],
    [8.0, "ASK", 10.03, 40, "D2", "D1", "UPDATE", 10.03, 40, True, 0, 2, 10.00, 10.02, 200, 50],
    [9.0, "ASK", 10.03, 0, "", "D2", "REMOVE", 10.03, 40, True, 40, 0, 10.00, 10.02, 200, 50],
    [21.0, "BID", 10.00, 0, "", "A", "REMOVE", 10.00, 100, True, 100, 0, 10.00, 10.02, 100, 50],
    [32.0, "BID", 10.00, 0, "", "B", "REMOVE", 10.00, 100, False, 0, 0, None, 10.02, 0, 50],
])
P_test, st = label_postings(T)
g = P_test.set_index("key")
assert set(g.index) == {"Q", "A", "B", "C", "D1"}, g.index
assert g.loc["A", "queue_ahead"] == 100 and g.loc["B", "queue_ahead"] == 400 and g.loc["Q", "queue_ahead"] == 0
assert g.loc["A", "event_full"] and abs(g.loc["A", "dur_full_s"] - 20.0) < 1e-6 and abs(g.loc["A", "dur_first_s"] - 5.0) < 1e-6
assert abs(g.loc["A", "frac_10s"] - 2 / 3) < 1e-9 and g.loc["A", "full_60s"] and not g.loc["A", "full_10s"]
assert not g.loc["B", "event_full"] and g.loc["B", "ended_by"] == "CANCEL_OR_MODIFY" and abs(g.loc["B", "dur_full_s"] - 30) < 1e-6
assert g.loc["B", "cens_60s"] and not g.loc["B", "any_60s"]
assert g.loc["C", "ended_by"] == "CANCEL_OR_MODIFY" and abs(g.loc["C", "dur_full_s"] - 3.0) < 1e-6  # price change ends it
assert g.loc["D1", "event_full"] and abs(g.loc["D1", "dur_full_s"] - 2.0) < 1e-6  # followed through the id change
assert g.loc["Q", "event_full"] and abs(g.loc["Q", "dur_full_s"] - 3.0) < 1e-6
assert abs(g.loc["A", "sec0"] - 1801.0) < 1e-6  # 10:00:01 New York
km = km_at(np.array([5.0, 30.0, 3.0]), np.array([1, 0, 1]), [10, 60])
assert abs(km[0] - 2 / 3) < 1e-9 and abs(km[1] - 2 / 3) < 1e-9, km
note("self-test passed", postings=len(P_test))
''')

md("## The plan and the Lab's L3 access")
code(r'''
import bmll2

_REFS: dict[str, pd.DataFrame] = {}


def bigi_for(ticker: str, mic: str, day: str) -> str:
    if mic not in _REFS:
        _REFS[mic] = bmll2.ticker_references(mic)
    r = _REFS[mic]
    cols = [c for c in ("exchange_ticker", "bb_ticker") if c in r.columns]
    hit = r[np.logical_or.reduce([r[c].astype(str) == ticker for c in cols])]
    if "security_type" in hit.columns and (hit["security_type"] == "Common Stock").any():
        hit = hit[hit["security_type"] == "Common Stock"]
    if hit.empty:
        raise LookupError(f"{ticker} not in ticker_references({mic})")
    bigis = hit["bigi"].dropna().astype(str).unique().tolist()
    if len(bigis) > 1:
        av = bmll2.available_market_data(bigis, day, day)
        bigis = av["bigi"].astype(str).unique().tolist() or bigis
    return bigis[0]


def load_l3(ticker: str, mic: str, day: str) -> tuple[pd.DataFrame, dict]:
    bigi = bigi_for(ticker, mic, day)
    Sec = getattr(bmll2, "NormalisedSecurity", None) or bmll2.Security
    sec = Sec.from_bigi(bigi, day)
    try:
        md = sec.market_data(feed="L3")
    except Exception:
        md = sec.market_data()
    try:
        l3 = md.incremental_book_L3()
    finally:
        try:
            md.close()
        except Exception:
            pass
    l3 = l3.to_pandas() if hasattr(l3, "to_pandas") else l3
    return l3, {"bigi": bigi, "market_data_class": type(md).__name__}
''', tag="l3_access")

code(r'''
if Path(PLAN_CSV).exists():
    plan = pd.read_csv(PLAN_CSV)
    plan.columns = [c.lower() for c in plan.columns]
    PLAN = [(str(r.ticker), str(r.mic), str(r.date)[:10]) for r in plan.itertuples()]
    note("plan", source=PLAN_CSV, ticker_days=len(PLAN))
else:
    PLAN = PILOT
    note("plan", source="built-in pilot", ticker_days=len(PLAN))
if MAX_TICKER_DAYS:
    PLAN = PLAN[:MAX_TICKER_DAYS]
''')

md("## Run the plan (in parallel; each finished ticker-day is saved to BMLL storage at once)")
code(r'''
import multiprocessing as mp
import zlib

SIZE_EDGES, SIZE_LAB = [0, 100, 500, 2000, np.inf], ["<=100", "100-500", "500-2k", ">2k"]
QA_EDGES, QA_LAB = [-1, 0, 500, 2000, 10000, np.inf], ["0", "1-500", "500-2k", "2k-10k", ">10k"]
DAYS = OUT / "l3_days"  # small per-ticker-day outputs, mirrored to BMLL storage (REMOTE/l3_days)
KINDS = ("sample.parquet", "daystats.json", "surface.csv", "surface_by_queue.csv", "bmll_check.csv")
SAMPLE_COLS = ["ticker", "mic", "date", "side", "price", "size0", "queue_ahead", "bmll_size_ahead", "level", "spread_ticks",
               "exec_same_hh_per_min", "exec_same_60s", "sec0", "dur_full_s", "event_full", "dur_first_s", "event_first",
               "full_60s", "level_b", "fp_anchor", "mean_size_day"]


def summarise(g):
    kmf = km_at(g["dur_full_s"].to_numpy(float), g["event_full"].to_numpy(bool), [10, 60, 300])
    kma = km_at(g["dur_first_s"].to_numpy(float), g["event_first"].to_numpy(bool), [60])
    return pd.Series({
        "n": len(g), "mean_size": g["size0"].mean(), "mean_queue_ahead": g["queue_ahead"].mean(),
        "km_full_10s": kmf[0], "km_full_60s": kmf[1], "km_full_300s": kmf[2], "km_any_60s": kma[0],
        "naive_full_60s": g["full_60s"].mean(), "naive_any_60s": g["any_60s"].mean(),
        "censored_60s": g["cens_60s"].mean(), "mean_frac_60s": g["frac_60s"].mean(),
    })


def aggregate(P):
    """Per ticker-day summary tables (cells of >= 5 orders): the surface, by queue, and levels 1-5 for BMLL."""
    A = P.copy()
    A["level_b"] = A["level"].clip(1, 6).fillna(-1).astype(int).astype(str).replace({"6": "6+", "-1": "NA"})
    A["size_b"] = pd.cut(A["size0"], SIZE_EDGES, labels=SIZE_LAB).astype(str)
    A["queue_b"] = pd.cut(A["queue_ahead"].fillna(-0.5), QA_EDGES, labels=QA_LAB).astype(str)
    A["half_hour"] = (A["sec0"] // 1800).clip(0, 12).astype(int)
    base = ["ticker", "mic", "date", "side"]
    surf = A.groupby(base + ["level_b", "size_b", "half_hour"], observed=True).apply(summarise).reset_index()
    qs = A.groupby(base + ["queue_b", "size_b"], observed=True).apply(summarise).reset_index()
    chk = A[A["level_b"].isin(["1", "2", "3", "4", "5"])].groupby(base + ["level_b"], observed=True).apply(summarise).reset_index()
    return {"surface.csv": surf[surf["n"] >= 5], "surface_by_queue.csv": qs[qs["n"] >= 5], "bmll_check.csv": chk}


def stem(ticker, mic, day):
    return f"{day}__{mic}_{ticker}"


def day_files(ticker, mic, day):
    return {k: DAYS / f"{stem(ticker, mic, day)}__{k}" for k in KINDS}


def is_done(ticker, mic, day):
    f = day_files(ticker, mic, day)
    if not all(p.exists() for p in f.values()):
        return False
    try:
        return int(json.loads(f["daystats.json"].read_text()).get("label_version", 0)) >= LABEL_VERSION
    except Exception:
        return False


def day_outputs(P, ticker, mic, day):
    """What notebooks 03 and 04 need from a ticker-day: a training sample (with the day's own naive fill rate and
    mean posted size computed on all its postings) and the day's statistics."""
    P = P.copy()
    P["level_b"] = P["level"].clip(1, 5).fillna(5).astype(int)
    P["fp_anchor"] = P.groupby(["side", "level_b"])["full_60s"].transform("mean")
    P["mean_size_day"] = P.groupby("side")["size0"].transform("mean")
    cells = []
    for (sd, lv), g in P.groupby(["side", "level_b"]):
        dur, ev = g["dur_full_s"].to_numpy(float), g["event_full"].to_numpy(bool)
        km = km_at(dur, ev, [10, 60, 300])
        cells.append({"side": sd, "level": int(lv), "n": int(len(g)),
                      "km": {"10": km[0], "60": km[1], "300": km[2]},
                      "naive": {str(t): float(((g["dur_full_s"] <= t) & g["event_full"]).mean()) for t in (10, 60, 300)},
                      "naive_full_60s": float(g["full_60s"].mean()), "km_full_60s": km[1]})
    hh = (P["sec0"] // 1800).clip(0, 12).astype(int)
    flow = P.assign(hh=hh).groupby(["side", "hh"])["exec_same_hh_per_min"].mean()
    stats = {"label_version": LABEL_VERSION, "ticker": ticker, "mic": mic, "date": day, "postings": int(len(P)),
             "cells": cells, "flow": [{"side": s, "hh": int(h), "per_min": float(v)} for (s, h), v in flow.items()],
             "mean_size": {k: float(v) for k, v in P.groupby("side")["size0"].mean().items()}}
    rng = np.random.default_rng(zlib.crc32(stem(ticker, mic, day).encode()))
    S = P if len(P) <= CAP_PER_TICKER_DAY else P.iloc[rng.choice(len(P), CAP_PER_TICKER_DAY, replace=False)]
    return S[[c for c in SAMPLE_COLS if c in S.columns]], stats


def process(task):
    ticker, mic, day = task
    t_start = time.time()
    try:
        l3, meta = load_l3(ticker, mic, day)
        schema = None
        if not (OUT / "l3_schema.json").exists():
            cats = {c: l3[c].astype(str).value_counts().head(30).to_dict() for c in l3.columns
                    if not pd.api.types.is_numeric_dtype(l3[c]) and l3[c].nunique() <= 30}
            schema = {"example": [ticker, mic, day], "meta": meta, "columns": {c: str(d) for c, d in l3.dtypes.items()},
                      "categoricals": cats, "first_ts": str(l3["event_timestamp"].min()),
                      "last_ts": str(l3["event_timestamp"].max())}
        t_load = time.time() - t_start
        P, stats = label_postings(l3)
        del l3
        P.insert(0, "date", day)
        P.insert(0, "mic", mic)
        P.insert(0, "ticker", ticker)
        f = day_files(ticker, mic, day)
        DAYS.mkdir(parents=True, exist_ok=True)
        S, ds = day_outputs(P, ticker, mic, day)
        S.to_parquet(f["sample.parquet"], index=False)
        for k, df in aggregate(P).items():
            df.to_csv(f[k], index=False)
        if EXPORT_POSTINGS:
            dest = OUT / "postings" / f"{stem(ticker, mic, day)}.parquet"
            dest.parent.mkdir(parents=True, exist_ok=True)
            P.to_parquet(dest, index=False)
        f["daystats.json"].write_text(json.dumps(ds, default=str))  # written last: marks the day as done
        return {"kind": "ticker-day", "ticker": ticker, "mic": mic, "date": day, "load_s": round(t_load, 1),
                "label_s": round(time.time() - t_start - t_load, 1), **meta, **stats, "schema": schema,
                "files": [str(p) for p in f.values()]}
    except Exception as e:
        return {"kind": "ticker-day FAILED", "ticker": ticker, "mic": mic, "date": day,
                "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1500:]}
    finally:
        gc.collect()


note("restored from BMLL storage", files=remote_restore("l3_days", DAYS), meta=remote_restore("meta", OUT))
pending = [t for t in PLAN if not is_done(*t)]
note("to do", ticker_days=len(pending), already_done=len(PLAN) - len(pending), workers=N_WORKERS)


def record(res, n):
    schema = res.pop("schema", None)
    if schema and not (OUT / "l3_schema.json").exists():
        (OUT / "l3_schema.json").write_text(json.dumps(schema, indent=1, default=str))
        remote_put(OUT / "l3_schema.json", "meta")
    for p in res.pop("files", []):  # save the day to BMLL storage now, so a wiped workspace loses nothing
        try:
            remote_put(Path(p), "l3_days")
        except Exception as e:
            res["upload_error"] = repr(e)[:200]
    print(f"[{n}/{len(pending)}]", end=" ")
    note(res.pop("kind"), **res)


if pending:
    record(process(pending[0]), 1)  # the first one alone: it writes the schema and shows the timing
    rest = pending[1:]
    if rest and N_WORKERS > 1:
        try:
            with mp.get_context("fork").Pool(N_WORKERS) as pool:
                for n, res in enumerate(pool.imap_unordered(process, rest), 2):
                    record(res, n)
        except Exception as e:  # e.g. no fork on this platform: carry on one at a time
            note("parallel run failed; continuing one at a time", error=repr(e))
            for n, t in enumerate([t for t in rest if not is_done(*t)], 2):
                record(process(t), n)
    else:
        for n, t in enumerate(rest, 2):
            record(process(t), n)
note("uploaded missing files", count=sync_up("l3_days", DAYS))
''')

md("## Package: surface, BMLL comparison, and the zip")
code(r'''
done = sorted(DAYS.glob("*__daystats.json"))
for k in ("surface", "surface_by_queue", "bmll_check"):
    parts = [pd.read_csv(f) for f in sorted(DAYS.glob(f"*__{k}.csv"))]
    if parts:
        pd.concat(parts, ignore_index=True).to_csv(OUT / f"{k}.csv", index=False)
samples = sorted(DAYS.glob("*__sample.parquet"))
prof = [pd.read_parquet(f) for f in samples[:: max(1, len(samples) // 20)]]  # a spread of up to ~20 ticker-days
if prof:
    S = pd.concat(prof, ignore_index=True)
    S.drop(columns=[c for c in ("ticker", "mic", "date", "price") if c in S.columns]).describe(include="all").T.to_csv(
        OUT / "postings_profile.csv")
note("packaged", ticker_days=len(done), plan=len(PLAN))
if EXPORT_POSTINGS and (OUT / "postings").exists():
    pd.concat([pd.read_parquet(f) for f in sorted((OUT / "postings").glob("*.parquet"))], ignore_index=True).drop(
        columns=["key"]).to_parquet(OUT / "postings_all.parquet", index=False)

# simulator example scripts, for the T3 validation notebook
try:
    import importlib, pkgutil
    import bmll2.simulation.examples as ex_pkg

    (OUT / "sim_examples").mkdir(exist_ok=True)
    for info in pkgutil.iter_modules(ex_pkg.__path__):
        m = importlib.import_module(f"bmll2.simulation.examples.{info.name}")
        (OUT / "sim_examples" / f"{info.name}.py").write_text(inspect.getsource(m))
    from bmll2.simulation.components.historical import utils as hu

    (OUT / "sim_examples" / "historical_utils_get_quotes.py").write_text(inspect.getsource(hu.get_quotes))
    note("simulator examples saved", files=len(list((OUT / "sim_examples").glob("*.py"))))
except Exception as e:
    note("simulator examples FAILED", error=f"{type(e).__name__}: {e}")

pd.DataFrame(LOG).to_csv(OUT / "run_log.csv", index=False)
json.dump({"plan_ticker_days": len(PLAN), "done": len(done), "taus": TAUS, "export_postings": EXPORT_POSTINGS,
           "label_version": LABEL_VERSION, "remote": REMOTE if USE_REMOTE else None,
           "bmll2": getattr(bmll2, "__version__", "?"), "finished_at": datetime.now(timezone.utc).isoformat()},
          open(OUT / "run_summary.json", "w"), indent=1)

pack = Path("simp_fill_l3_pack")
shutil.rmtree(pack, ignore_errors=True)
shutil.copytree(OUT, pack, ignore=shutil.ignore_patterns("postings", "l3_days", ".ipynb_checkpoints"))
zp = shutil.make_archive("simp_fill_l3", "zip", pack)
shutil.rmtree(pack, ignore_errors=True)
remote_put(Path(zp), "out")
print(f"\nDownload {zp} (file browser: right-click -> Download). Also saved to BMLL storage: {REMOTE}/out/")
''')


nb = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                                   "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}
for c in nb["cells"]:
    lines = c["source"].split("\n")
    c["source"] = [l + "\n" for l in lines[:-1]] + [lines[-1]]
json.dump(nb, open(sys.argv[1], "w"), indent=1)
print("cells:", len(cells))
