"""Build research/tca_model/01_tca_target_from_l3_fast_v2.ipynb (run it in the BMLL Data Lab).

Reuses notebook 02's tagged cells (fill_model): BMLL storage, the L3 helpers, and the Lab's L3 access.
    python3 build_01_target.py ../01_tca_target_from_l3_fast_v2.ipynb
"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NB02 = json.loads((HERE.parents[1] / "fill_model" / "02_label_postings_from_l3.ipynb").read_text())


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
# SIMP TCA: start-to-close slippage target from L3 (notebook 01)

Runs **inside the BMLL Data Lab** (upload it with `tca_l3_plan.csv`, then **Run → Run All Cells**).

For each ticker-day of the plan it rebuilds the **visible order book every minute** from `incremental_book_L3`,
then prices hypothetical **parent orders worked from a start time to the close**:

- start times 09:31, 10:00, 10:30, 11:00, 12:00, 13:00, 14:00, 15:00, 15:30;
- sizes 0.05 %, 0.1 %, 0.25 %, 0.5 %, 1 %, 2 %, 5 %, 10 % of ADV30 (from the plan); buy and sell;
- schedule: TWAP, one marketable child order a minute until 15:59, each walking the book of that minute.

For each parent order it records the **slippage against the arrival mid** (`is_bps`, the regression target) and its
parts: `crossing_bps` (child prices against the mid when they traded: spread and depth) and `drift_bps` (the mid's
move from arrival to the children, the timing part). Also slippage against the close and against the venue VWAP.

**What this target leaves out.** The book is replayed as it happened: other traders do not react to our orders and
a child does not deplete the book for the next one (they are a minute apart). So it measures spread, depth and
timing costs, not the lasting price impact of a large order. Real fills are needed for that.

**What comes back.** Per parent order: bps, share counts, flags. No prices, no order-level BMLL data.

| Output | Where | In the zip? |
|---|---|---|
| per ticker-day parent orders and day statistics | `simp_tca_l3/days/`, **and BMLL storage `/simp_tca/days/`** | no (merged below) |
| all parent orders: `tca_targets.parquet` | `simp_tca_l3/` | yes |
| means by start time and size | `simp_tca_l3/tca_targets_summary.csv` | yes |
| L3 schema, timings, book checks, errors | `simp_tca_l3/` | yes |

Interrupted, or the workspace was wiped? Run All again: finished ticker-days are restored from BMLL storage.
The full plan (every name with start-to-close history on every such day, ~40,000 ticker-days for March–June
2026) takes roughly 5 hours with 16 workers (`simp lab tca-plan` prints its estimate); it can run in pieces. When it finishes, download
**`simp_tca_target.zip`** (file browser, right-click → Download) and bring it back to SIMP:
`uv run simp data tca-dataset --targets ~/Downloads/simp_tca_target.zip`.
''')

code(r'''
# ---- settings
PLAN_CSV = "tca_l3_plan.csv"         # from `simp lab tca-plan`; without it the small pilot below is used
PILOT = [  # (ticker, mic, date): ADV30 is then estimated from the day itself (flagged)
    ("AAPL", "XNAS", "2026-03-11"), ("KO", "XNYS", "2026-03-11"), ("JPM", "XNYS", "2026-02-18"),
    ("COST", "XNAS", "2026-02-18"),
]
START_MIN = (1, 30, 60, 90, 120, 150, 180, 210, 240, 270, 300, 330, 360)  # parent start, minutes after 09:30
                                                          # (one per 30-minute bucket 0..12)
PCT_ADV30 = (0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0)  # parent size, % of ADV30
LAST_CHILD_MIN = 389                 # 15:59; the closing auction is not used
MAX_LEVELS = 500                     # book levels kept per side for walking the book
PRICE_BAND = 0.10                    # resting orders more than 10% through the touch are not depth (stray far-off
                                     # orders); shares the band cannot fill count as beyond_depth
DEFAULT_LIT_SHARE = 0.35             # this venue's share of lit volume when the plan has none (pilot)
PILOT_VENUE_SHARE = 0.15             # pilot only: ADV30 ~ the day's executions on this venue / this share
MAX_TICKER_DAYS = None               # e.g. 2 for a quick first run
N_WORKERS = 24                       # ticker-days in parallel (32 CPUs, 260 GB); 1 = one at a time
UPLOAD_EVERY = 300                   # finished ticker-days per bundle saved to BMLL storage (one upload, not 4 a day)
PRINT_EVERY = 200                    # one progress line per this many ticker-days (failures are always printed)
WORK = "simp_tca_l3"
TARGET_VERSION = 3                   # ticker-days made by an older version are made again
                                     # (2: venue share, price band; 3: all 13 start buckets, FIGI lookup)
REMOTE = "/simp_tca"                 # folder in your BMLL *user* storage area: survives a wiped workspace
USE_REMOTE = True
TAUS = (1, 10, 60, 300)              # used by the shared L3 helpers' defaults
TICK = 0.01
''')

code(r'''
# ---- imports and helpers
import gc, json, math, os, shutil, sys, time, traceback, zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(WORK)
OUT.mkdir(parents=True, exist_ok=True)
DAYS = OUT / "days"
DAYS.mkdir(parents=True, exist_ok=True)
LOG: list[dict] = []
SESSION_S = 23_400  # 09:30-16:00 New York
NS = 1_000_000_000


def note(kind, **kw):
    LOG.append({"kind": kind, "at": datetime.now(timezone.utc).isoformat(), **kw})
    print(kind, {k: (str(v)[:300]) for k, v in kw.items()})
''')

md("## BMLL storage (shared with the fill notebooks)")
code(tagged("storage"), tag="storage")

md("## L3 helpers (shared with the fill notebooks: ids, sides, New York time)")
code(tagged("labeller"), tag="labeller")

md(r'''
## The minute book

`minute_book` replays every L3 book delta (an insert adds its size at its price; a remove or modify takes the old
size off the old price; a modify adds the new size at the new price) and keeps, at each minute, the best
`MAX_LEVELS` levels of each side as cumulative shares and notional. The best prices are taken from BMLL's own
`best_bid_price` / `best_ask_price` columns, and the share of minutes where the rebuilt book agrees with them is
reported as a data check.
''')
code(r'''
BIG = 10**15  # key = side * BIG + price in micro-dollars


def minute_book(l3: pd.DataFrame, n_min: int = 391, max_levels: int = MAX_LEVELS) -> dict:
    """Visible book at each minute m = 0..n_min-1 (events up to 09:30 + m minutes)."""
    df = l3.reset_index(drop=True)
    act = df["lob_action"].astype(str).str.strip().str.upper().to_numpy()
    ns, sec = to_ny(df["event_timestamp"])
    if len(ns) > 1 and not (np.diff(ns) >= 0).all():
        o = np.argsort(ns, kind="stable")
        df, act, ns, sec = df.iloc[o].reset_index(drop=True), act[o], ns[o], sec[o]
    price = pd.to_numeric(df["price"], errors="coerce").to_numpy(dtype=float)
    size = pd.to_numeric(df["size"], errors="coerce").fillna(0).to_numpy(dtype=float)
    oprice = pd.to_numeric(df["old_price"], errors="coerce").to_numpy(dtype=float)
    osize = pd.to_numeric(df["old_size"], errors="coerce").fillna(0).to_numpy(dtype=float)
    sd = np.where(_side(df["side"]).to_numpy() == "ASK", 1, 0).astype(np.int64)
    ex = _bool(df["order_executed"]).to_numpy()
    exsz = pd.to_numeric(df["execution_size"], errors="coerce").fillna(0).to_numpy(dtype=float)

    is_ins, is_rem, is_upd = act == "INSERT", act == "REMOVE", np.isin(act, ["UPDATE", "SKIP"])
    m_out = (is_rem | is_upd) & np.isfinite(oprice) & (osize != 0)
    m_in = (is_ins | is_upd) & np.isfinite(price) & (size != 0)
    rows = np.concatenate([np.flatnonzero(m_out), np.flatnonzero(m_in)])
    keys = np.concatenate([sd[m_out] * BIG + np.round(oprice[m_out] * 1e6).astype(np.int64),
                           sd[m_in] * BIG + np.round(price[m_in] * 1e6).astype(np.int64)])
    d = np.concatenate([-osize[m_out], size[m_in]])
    o = np.argsort(rows, kind="stable")
    rows, keys, d = rows[o], keys[o], d[o]
    uk, kid = np.unique(keys, return_inverse=True)
    k_side, k_px = uk // BIG, (uk % BIG) / 1e6
    n_bid = int((k_side == 0).sum())  # uk is sorted: bids (ascending price), then asks (ascending price)

    base = float(np.median(ns.astype(float) - sec * NS)) if len(ns) else 0.0  # 09:30 New York, ns since epoch
    cut_ev = np.searchsorted(ns, base + np.arange(n_min) * 60 * NS, side="right")  # events <= 09:30 + m min
    cut_d = np.searchsorted(rows, cut_ev, side="left")

    bests = {c: pd.to_numeric(df[c], errors="coerce").to_numpy(dtype=float) for c in ("best_bid_price", "best_ask_price")
             if c in df.columns}
    book = np.zeros(len(uk))
    out = {"bb": np.full(n_min, np.nan), "ba": np.full(n_min, np.nan), "agree": np.zeros(n_min, bool),
           "ask": [None] * n_min, "bid": [None] * n_min}
    lo = 0
    for m in range(n_min):
        hi = cut_d[m]
        if hi > lo:
            book += np.bincount(kid[lo:hi], weights=d[lo:hi], minlength=len(uk))
            lo = hi
        bpx, bq = k_px[:n_bid][::-1], book[:n_bid][::-1]  # bids, best (highest) first
        apx, aq = k_px[n_bid:], book[n_bid:]
        bpx, bq = bpx[bq > 0.5], bq[bq > 0.5]
        apx, aq = apx[aq > 0.5], aq[aq > 0.5]
        r = cut_ev[m] - 1
        bb_b = bests["best_bid_price"][r] if "best_bid_price" in bests and r >= 0 else np.nan
        ba_b = bests["best_ask_price"][r] if "best_ask_price" in bests and r >= 0 else np.nan
        bb_r = bpx[0] if len(bpx) else np.nan
        ba_r = apx[0] if len(apx) else np.nan
        out["agree"][m] = bool(np.isclose(bb_b, bb_r) and np.isclose(ba_b, ba_r))
        bb = bb_b if np.isfinite(bb_b) else bb_r
        ba = ba_b if np.isfinite(ba_b) else ba_r
        if not (np.isfinite(bb) and np.isfinite(ba) and 0 < bb < ba):
            continue
        keep_b, keep_a = bpx <= bb + 1e-9, apx >= ba - 1e-9  # drop stale levels through BMLL's best prices
        keep_b &= bpx >= bb * (1 - PRICE_BAND)  # and stray orders far from the touch
        keep_a &= apx <= ba * (1 + PRICE_BAND)
        for s_, px, q in (("bid", bpx[keep_b], bq[keep_b]), ("ask", apx[keep_a], aq[keep_a])):
            px, q = px[:max_levels], q[:max_levels]
            if len(q):
                out[s_][m] = (np.concatenate([[0.0], np.cumsum(q)]), np.concatenate([[0.0], np.cumsum(q * px)]))
        out["bb"][m], out["ba"][m] = bb, ba

    # executions per minute on this venue (price of the resting order that traded)
    xp = np.where(np.isfinite(oprice), oprice, price)
    mx = ex & (exsz > 0) & np.isfinite(xp) & (sec >= 0) & (sec < SESSION_S)
    mi = np.clip((sec[mx] // 60).astype(int), 0, 389)
    out["exec_vol"] = np.bincount(mi, weights=exsz[mx], minlength=390)
    out["exec_not"] = np.bincount(mi, weights=exsz[mx] * xp[mx], minlength=390)
    out["rows"], out["levels"] = len(df), len(uk)
    return out


def walk(curve, q):
    """Notional and unfilled-by-visible-depth shares of taking q (array) shares from a cumulative book curve;
    shares beyond the visible depth are priced at the last visible level."""
    sh, no = curve
    q = np.asarray(q, dtype=float)
    inside = np.minimum(q, sh[-1])
    notional = np.interp(inside, sh, no)
    last = (no[-1] - no[-2]) / (sh[-1] - sh[-2]) if len(sh) > 1 and sh[-1] > sh[-2] else np.nan
    beyond = q - inside
    return notional + beyond * last, beyond
''', tag="book")

md("## Self-test on a hand-built book (must pass before touching real data)")
code(r'''
def _l3(rows):
    cols = ["event_timestamp", "side", "price", "size", "order_id", "old_order_id", "lob_action", "old_price",
            "old_size", "order_executed", "execution_size", "best_bid_price", "best_ask_price"]
    return pd.DataFrame(rows, columns=cols)


T = lambda hhmmss: pd.Timestamp(f"2026-03-11 {hhmmss}", tz="America/New_York").tz_convert("UTC").tz_localize(None)
_rows = [
    [T("09:30:05"), "ASK", 10.01, 100, "a1", "", "INSERT", np.nan, 0, False, 0, 9.99, 10.01],
    [T("09:30:06"), "ASK", 10.02, 200, "a2", "", "INSERT", np.nan, 0, False, 0, 9.99, 10.01],
    [T("09:30:07"), "BID", 9.99, 100, "b1", "", "INSERT", np.nan, 0, False, 0, 9.99, 10.01],
    [T("09:30:08"), "BID", 9.98, 300, "b2", "", "INSERT", np.nan, 0, False, 0, 9.99, 10.01],
    # 09:31:30: a1 fully executed (remove), b2 partly executed (100 of 300)
    [T("09:31:30"), "ASK", np.nan, 0, "", "a1", "REMOVE", 10.01, 100, True, 100, 9.99, 10.02],
    [T("09:31:31"), "BID", 9.98, 200, "b2", "b2", "UPDATE", 9.98, 300, True, 100, 9.99, 10.02],
    # 09:32:10: b1 moves up to 10.00 (modify: off 9.99, on 10.00)
    [T("09:32:10"), "BID", 10.00, 100, "b1", "b1", "UPDATE", 9.99, 100, False, 0, 10.00, 10.02],
]
_b = minute_book(_l3(_rows), n_min=4)
assert _b["agree"][1:].all(), _b["agree"]
assert np.allclose(_b["ask"][1][0], [0, 100, 300]) and np.allclose(_b["ask"][1][1], [0, 1001, 3005])
n, beyond = walk(_b["ask"][1], [250])
assert abs(n[0] / 250 - (100 * 10.01 + 150 * 10.02) / 250) < 1e-9 and beyond[0] == 0
assert np.allclose(_b["ask"][2][0], [0, 200]) and _b["ba"][2] == 10.02          # a1 gone at minute 2
assert np.allclose(_b["bid"][2][0], [0, 100, 300])                               # 100 @ 9.99, 200 @ 9.98
assert _b["bb"][3] == 10.00 and np.allclose(_b["bid"][3][1], [0, 1000, 2996])    # b1 now at 10.00
n, beyond = walk(_b["ask"][3], [500])
assert beyond[0] == 300 and abs(n[0] - 500 * 10.02) < 1e-9                       # beyond depth: last level
assert abs(_b["exec_vol"][1] - 200) < 1e-9 and abs(_b["exec_not"][1] - (1001 + 998)) < 1e-9
# a stray ask 50% through the touch is not depth: it is outside PRICE_BAND
_far = minute_book(_l3(_rows[:4] + [[T("09:30:09"), "ASK", 15.00, 10_000, "a9", "", "INSERT", np.nan, 0, False, 0,
                                     9.99, 10.01]]), n_min=2)
assert np.allclose(_far["ask"][1][0], [0, 100, 300])
note("self-test passed")
''')

md(r'''
## Parent orders

`parents` prices every (start, size, side) combination of a ticker-day from the same minute books. A parent of
Q shares starting at minute s sends Q / K shares at each minute s+1 … 15:59 (K children). Signs: positive = cost.

Q is a share of the **consolidated** ADV30 (CRSP), but this is one venue's book, which carries only ~10% of
consolidated volume. So each child takes `venue_share` (the venue's share of lit volume, ~30% on NYSE, ~40% on
Nasdaq, from the plan) of its shares from this book: the order is assumed split across lit venues in proportion
to their volume, every venue's book shaped like this one, and no dark or off-exchange fills. Resting orders more
than `PRICE_BAND` (10%) through the touch are not counted as depth; what the band cannot fill is
`beyond_depth_frac`, priced at the last level inside it.
''')
code(r'''
def parents(B: dict, adv30: float, venue_share: float = 1.0) -> pd.DataFrame:
    """TWAP parents from each start to 15:59, one marketable child a minute. The order is sized on the
    consolidated ADV30, but this is one venue's book: each child takes ``venue_share`` (this venue's share of lit
    volume) of its shares here, as if the order were split across lit venues in proportion to their volume and
    every venue's book looked like this one. Costs are per share of that slice."""
    bb = pd.Series(B["bb"]).ffill().to_numpy()  # a minute with no valid book uses the last one
    ba = pd.Series(B["ba"]).ffill().to_numpy()
    mid_ff = (bb + ba) / 2
    rows = []
    for side, sgn, curve_k in (("BUY", 1.0, "ask"), ("SELL", -1.0, "bid")):
        curves = B[curve_k]
        last = None
        filled = []
        for c in curves:  # carry the last valid book forward
            last = c if c is not None else last
            filled.append(last)
        for s in START_MIN:
            arr = mid_ff[s]
            ks = np.arange(s + 1, LAST_CHILD_MIN + 1)
            ks = ks[[filled[k] is not None for k in ks]]
            if not (np.isfinite(arr) and arr > 0) or len(ks) == 0:
                continue
            K = len(ks)
            Q = np.array([p / 100 * adv30 for p in PCT_ADV30])
            q = Q / K
            qv = q * venue_share  # the child's slice on this venue
            notional = np.zeros(len(Q))
            beyond = np.zeros(len(Q))
            for k in ks:
                n_, b_ = walk(filled[k], qv)
                notional += n_
                beyond += b_
            avg = notional / (qv * K)
            m_k = mid_ff[ks]
            twap_mid = float(np.nanmean(m_k))
            close_mid = float(mid_ff[LAST_CHILD_MIN])
            vol = B["exec_vol"][s:390].sum()
            vwap = B["exec_not"][s:390].sum() / vol if vol > 0 else np.nan
            lr = np.diff(np.log(mid_ff[s : LAST_CHILD_MIN + 1]))
            spr = (ba[ks] - bb[ks]) / ((ba[ks] + bb[ks]) / 2) * 1e4
            opp0 = filled[s] if filled[s] is not None else filled[ks[0]]
            for i, pct in enumerate(PCT_ADV30):
                rows.append({
                    "start_min": s, "start_bucket": s // 30, "side": side, "pct_adv30_plan": pct, "qty": Q[i],
                    "n_children": K, "child_qty": q[i], "venue_share": venue_share, "child_qty_venue": qv[i],
                    "is_bps": sgn * (avg[i] - arr) / arr * 1e4,
                    "crossing_bps": sgn * (avg[i] - twap_mid) / arr * 1e4,
                    "drift_bps": sgn * (twap_mid - arr) / arr * 1e4,
                    "slip_close_bps": sgn * (avg[i] - close_mid) / close_mid * 1e4,
                    "slip_vwap_bps": sgn * (avg[i] - vwap) / vwap * 1e4 if np.isfinite(vwap) else np.nan,
                    "beyond_depth_frac": beyond[i] / (qv[i] * K),
                    "arrival_spread_bps": (ba[s] - bb[s]) / arr * 1e4 if np.isfinite(ba[s]) else np.nan,
                    "realised_spread_bps": float(np.nanmean(spr)),
                    "realised_vol_bps": float(np.sqrt(np.nansum(lr ** 2)) * 1e4),
                    "venue_volume_stc": float(vol),
                    "qty_over_venue_volume_stc": Q[i] / vol if vol > 0 else np.nan,
                    "venue_qty_over_venue_volume_stc": Q[i] * venue_share / vol if vol > 0 else np.nan,
                    "touch_opp_shares_arrival": float(opp0[0][1]) if opp0 is not None and len(opp0[0]) > 1 else np.nan,
                })
    return pd.DataFrame(rows)


_P = parents(_b | {"bb": np.r_[_b["bb"], [np.nan] * 387], "ba": np.r_[_b["ba"], [np.nan] * 387],
                   "ask": _b["ask"] + [None] * 387, "bid": _b["bid"] + [None] * 387,
                   "exec_vol": _b["exec_vol"], "exec_not": _b["exec_not"]}, adv30=1_000)
assert len(_P) and (_P["n_children"] > 0).all() and _P["is_bps"].notna().all()
assert (_P.loc[_P["side"] == "BUY", "is_bps"] >= -1e-6).all()  # a buyer never beats the mid on a static book
_Pv = parents(_b | {"bb": np.r_[_b["bb"], [np.nan] * 387], "ba": np.r_[_b["ba"], [np.nan] * 387],
                    "ask": _b["ask"] + [None] * 387, "bid": _b["bid"] + [None] * 387,
                    "exec_vol": _b["exec_vol"], "exec_not": _b["exec_not"]}, adv30=1_000, venue_share=0.3)
assert np.allclose(_Pv["child_qty_venue"], 0.3 * _Pv["child_qty"])
assert (_Pv["crossing_bps"].to_numpy() <= _P["crossing_bps"].to_numpy() + 1e-9).all()  # a smaller slice walks less
assert (_Pv["beyond_depth_frac"].to_numpy() <= _P["beyond_depth_frac"].to_numpy() + 1e-12).all()
note("parent-order self-test passed", rows=len(_P))
''', tag="parents")

md("## The plan and the Lab's L3 access")
code(tagged("l3_access"), tag="l3_access")
code(r'''
def _security(how, key, day):
    Sec = getattr(bmll2, "NormalisedSecurity", None) or bmll2.Security
    if how != "listing_id":
        return Sec.from_bigi(key, day)
    f = getattr(Sec, "from_listing_id", None) or getattr(bmll2.Security, "from_listing_id")
    for call in (lambda: f(key, day), lambda: f(key, date=day), lambda: f(key)):
        try:
            return call()
        except TypeError:
            continue
    raise LookupError(f"from_listing_id({key}) takes neither (id, date) nor (id)")


def _l3_from_bigi(bigi, day, how="figi"):
    sec = _security(how, bigi, day)
    try:
        md_ = sec.market_data(feed="L3")
    except Exception:
        md_ = sec.market_data()
    try:
        l3 = md_.incremental_book_L3()
    finally:
        try:
            md_.close()
        except Exception:
            pass
    l3 = l3.to_pandas() if hasattr(l3, "to_pandas") else l3
    return l3, type(md_).__name__


def _candidate_bigis(ticker, mic):
    """Every security the Lab's ticker list has under this ticker on this venue, common stock first: a
    reused ticker (SNDK: the SanDisk WDC bought in 2016, and the one it spun off in 2025) has several."""
    if mic not in _REFS:
        _REFS[mic] = bmll2.ticker_references(mic)
    r = _REFS[mic]
    cols = [c for c in ("exchange_ticker", "bb_ticker") if c in r.columns]
    hit = r[np.logical_or.reduce([r[c].astype(str) == ticker for c in cols])] if cols else r.iloc[:0]
    if "security_type" in hit.columns:
        hit = hit.assign(_cs=(hit["security_type"] != "Common Stock")).sort_values("_cs", kind="stable")
    return list(dict.fromkeys(hit["bigi"].dropna().astype(str))) if "bigi" in hit.columns else []


def load_l3_any(ticker, mic, day, figi="", bmll_ticker="", listing_id=-1):
    """L3 for a listing: by its BMLL listing id first (SIMP's security map: the very listing its features come
    from; the Lab's ticker list is out of date: no CEG or WBD, SNDK and GEN point at the companies that had
    the ticker before), then by FIGI (the Lab's bigi), then every security the Lab lists under the ticker (and
    its BMLL and share-class spellings) until one has data that day."""
    errors = []
    tried = set()

    def attempt(bigi, how):
        tried.add(bigi)
        try:
            l3, cls = _l3_from_bigi(bigi, day, "listing_id" if how == "listing_id" else "figi")
            if len(l3):
                return l3, {"bigi": bigi, "market_data_class": cls, "lookup": how}
            errors.append(f"{how} {bigi}: no rows")
        except Exception as e:
            errors.append(f"{how} {bigi}: {type(e).__name__}: {str(e)[:100]}")
        return None

    if listing_id is not None and int(listing_id) > 0:
        got = attempt(int(listing_id), "listing_id")
        if got:
            return got
    if figi:
        got = attempt(figi, "figi")
        if got:
            return got
    names = []
    for t in (ticker, bmll_ticker):
        if t:
            names += [t, t.replace(".", " "), t.replace("/", " "), t.replace(" ", "."), t.replace(" ", "/")]
    if ticker in ("BRK", "BF"):
        names += [ticker + " B", ticker + ".B"]
    for t in dict.fromkeys(n for n in names if n):
        try:
            cands = _candidate_bigis(t, mic)
        except Exception as e:
            errors.append(f"{t}: {type(e).__name__}: {str(e)[:100]}")
            continue
        if not cands:
            errors.append(f"{t}: not in ticker_references({mic})")
        for b in cands:
            if b not in tried:
                got = attempt(b, f"ticker {t}")
                if got:
                    return got
    raise LookupError("; ".join(errors))
''')
code(r'''
if Path(PLAN_CSV).exists():
    plan = pd.read_csv(PLAN_CSV)
    plan.columns = [c.lower() for c in plan.columns]
    if "venue_share" not in plan.columns:
        plan["venue_share"] = DEFAULT_LIT_SHARE
        note("the plan has no venue_share: using DEFAULT_LIT_SHARE", value=DEFAULT_LIT_SHARE)
    for c in ("figi", "bmll_ticker", "listing_id"):
        if c not in plan.columns:
            plan[c] = None
    txt = lambda v: str(v) if isinstance(v, str) and v and v.lower() != "nan" else ""
    lid = lambda v: int(float(v)) if v is not None and str(v).strip() not in ("", "nan", "None") else -1
    PLAN = [(str(r.ticker), str(r.mic), str(r.date)[:10], int(r.permno), float(r.adv30), float(r.venue_share),
             txt(r.figi), txt(r.bmll_ticker), lid(r.listing_id)) for r in plan.itertuples()]
    note("plan", source=PLAN_CSV, ticker_days=len(PLAN))
else:
    PLAN = [(t, m, d, -1, float("nan"), DEFAULT_LIT_SHARE, "", "", -1) for t, m, d in PILOT]
    note("plan", source="built-in pilot (ADV30 estimated from the day)", ticker_days=len(PLAN))
if MAX_TICKER_DAYS:
    PLAN = PLAN[:MAX_TICKER_DAYS]
''')

md("## Run the plan (in parallel; each finished ticker-day is saved to BMLL storage at once)")
code(r'''
import multiprocessing as mp


def stem(ticker, mic, day):
    return f"{day}__{mic}_{ticker}"


def day_files(ticker, mic, day):
    return {"parents": DAYS / f"{stem(ticker, mic, day)}__parents.parquet",
            "stats": DAYS / f"{stem(ticker, mic, day)}__daystats.json"}


def is_done(ticker, mic, day, permno=-1, adv30=float("nan"), venue_share=float("nan"), figi="", bmll_ticker="",
            listing_id=-1):
    f = day_files(ticker, mic, day)
    if not all(p.exists() for p in f.values()):
        return False
    try:
        st = json.loads(f["stats"].read_text())
    except Exception:
        return False
    if int(st.get("target_version", 0)) < TARGET_VERSION:
        return False
    # a day saved by the pilot (ADV30 guessed, no permno) is redone when the plan has it with a real ADV30
    return not (permno >= 0 and st.get("adv_source") != "plan")


def process(task):
    ticker, mic, day, permno, adv30, venue_share, figi, bmll_ticker, listing_id = task
    t0 = time.time()
    try:
        l3, meta = load_l3_any(ticker, mic, day, figi, bmll_ticker, listing_id)
        schema = None
        if not (OUT / "l3_schema.json").exists():
            schema = {"example": [ticker, mic, day], "meta": meta, "columns": {c: str(d) for c, d in l3.dtypes.items()}}
        t_load = time.time() - t0
        B = minute_book(l3)
        del l3
        adv_source = "plan"
        if not (np.isfinite(adv30) and adv30 > 0):
            adv30, adv_source = float(B["exec_vol"].sum()) / PILOT_VENUE_SHARE, "day_venue_volume_proxy"
        if not (np.isfinite(venue_share) and 0 < venue_share <= 1):
            venue_share = DEFAULT_LIT_SHARE
        P = parents(B, adv30, venue_share)
        P.insert(0, "adv_source", adv_source)
        P.insert(0, "adv30", adv30)
        P.insert(0, "permno", permno)
        P.insert(0, "date", day)
        P.insert(0, "mic", mic)
        P.insert(0, "ticker", ticker)
        agree = float(B["agree"][1:390].mean())
        P["book_agree_share"] = agree
        f = day_files(ticker, mic, day)
        P.to_parquet(f["parents"], index=False)
        stats = {"target_version": TARGET_VERSION, "ticker": ticker, "mic": mic, "date": day, "rows": len(P),
                 "l3_rows": B["rows"], "price_levels": B["levels"], "book_agree_share": agree,
                 "valid_minutes": int(np.isfinite(B["bb"][1:390]).sum()), "adv_source": adv_source,
                 "venue_share": venue_share,
                 "load_s": round(t_load, 1), "book_s": round(time.time() - t0 - t_load, 1)}
        f["stats"].write_text(json.dumps(stats))  # written last: marks the day as done
        return {"kind": "ticker-day", **stats, **meta, "schema": schema, "files": [str(p) for p in f.values()]}
    except Exception as e:
        return {"kind": "ticker-day FAILED", "ticker": ticker, "mic": mic, "date": day,
                "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1500:]}
    finally:
        gc.collect()


import tarfile

UP_LOG = OUT / "uploaded.txt"          # day files already in BMLL storage (one name per line)
BUNDLES_SEEN = OUT / "bundles_restored.txt"
UPLOADED = set(UP_LOG.read_text().split()) if UP_LOG.exists() else set()


def mark_uploaded(names):
    names = [n for n in names if n not in UPLOADED]
    if names:
        with UP_LOG.open("a") as f:
            f.write("\n".join(names) + "\n")
        UPLOADED.update(names)


def put_bundle(paths):
    """Save many day files to BMLL storage as one tar: one upload instead of four calls per day."""
    paths = [Path(p) for p in paths if Path(p).exists()]
    if not (USE_REMOTE and paths):
        return 0
    tmp = OUT / f"days_{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}.tar"
    with tarfile.open(tmp, "w") as t:
        for p in paths:
            t.add(p, arcname=p.name)
    try:
        remote_put(tmp, "bundles")
    finally:
        tmp.unlink(missing_ok=True)
    mark_uploaded([p.name for p in paths])
    return len(paths)


def restore_bundles():
    """Unpack every bundle in BMLL storage not unpacked here yet (after a wiped workspace: all of them)."""
    if not USE_REMOTE:
        return 0
    seen = set(BUNDLES_SEEN.read_text().split()) if BUNDLES_SEEN.exists() else set()
    n = 0
    for b in remote_names("bundles"):
        if not b.endswith(".tar") or b in seen:
            continue
        _b2().get_file(f"{REMOTE}/bundles/{b}", local_dir=str(OUT), local_filename=b)
        with tarfile.open(OUT / b) as t:
            members = [m for m in t.getmembers() if m.isfile() and "/" not in m.name and not (DAYS / m.name).exists()]
            try:
                t.extractall(DAYS, members=members, filter="data")
            except TypeError:  # Python without extraction filters
                t.extractall(DAYS, members=members)
            mark_uploaded(t.getnames())
        (OUT / b).unlink(missing_ok=True)
        with BUNDLES_SEEN.open("a") as f:
            f.write(b + "\n")
        n += len(members)
    return n


try:
    legacy = remote_names("days")    # days an earlier version saved one file at a time
    mark_uploaded(legacy)
    have_local = {p.name for p in DAYS.glob("*")}
    got = 0
    for name in legacy:
        if name and name not in have_local:
            _b2().get_file(f"{REMOTE}/days/{name}", local_dir=str(DAYS), local_filename=name)
            got += 1
    note("restored from BMLL storage", single_files=got, from_bundles=restore_bundles(),
         meta=remote_restore("meta", OUT), already_saved=len(UPLOADED))
except Exception as e:
    note("BMLL storage restore failed (carrying on with the local disk)", error=repr(e)[:300])
pending = [t for t in PLAN if not is_done(*t)]
note("to do", ticker_days=len(pending), already_done=len(PLAN) - len(pending), workers=N_WORKERS)

TO_SAVE = []
STATS = {"ok": 0, "failed": 0, "t0": time.time()}


def flush(final=False):
    """Save finished days to BMLL storage, a bundle at a time; at the end, every local day file not saved yet
    (including days finished before an interruption)."""
    global TO_SAVE
    if final:
        TO_SAVE = [p for p in sorted(DAYS.glob("*")) if p.is_file() and p.name not in UPLOADED]
    while TO_SAVE and (final or len(TO_SAVE) >= 2 * UPLOAD_EVERY):
        chunk, TO_SAVE = TO_SAVE[: 2 * UPLOAD_EVERY], TO_SAVE[2 * UPLOAD_EVERY:]
        try:
            put_bundle(chunk)
        except Exception as e:  # keep going; the files stay local and the final flush retries them
            note("BMLL storage upload failed (will retry at the end)", error=repr(e)[:200])
            if final:
                break


def record(res, n):
    schema = res.pop("schema", None)
    if schema and not (OUT / "l3_schema.json").exists():
        (OUT / "l3_schema.json").write_text(json.dumps(schema, indent=1, default=str))
        try:
            remote_put(OUT / "l3_schema.json", "meta")
        except Exception as e:
            res["upload_error"] = repr(e)[:200]
    TO_SAVE.extend(Path(p) for p in res.pop("files", []))
    kind = res.pop("kind")
    LOG.append({"kind": kind, "at": datetime.now(timezone.utc).isoformat(), **res})  # full detail: run_log.json
    STATS["failed" if kind.endswith("FAILED") else "ok"] += 1
    if kind.endswith("FAILED"):
        print(f"[{n}/{len(pending)}] FAILED", res.get("ticker"), res.get("date"), str(res.get("error"))[:200])
    if n == 1 or n % PRINT_EVERY == 0 or n == len(pending):
        el = time.time() - STATS["t0"]
        rate = n / el if el > 0 else 0.0
        eta = (len(pending) - n) / rate / 3600 if rate > 0 else float("nan")
        print(f"[{n}/{len(pending)}] ok {STATS['ok']} failed {STATS['failed']} | {rate:.1f} ticker-days/s | "
              f"ETA {eta:.1f} h | last {res.get('ticker')} {res.get('date')} rows {res.get('rows')} "
              f"agree {res.get('book_agree_share')}", flush=True)
    flush()


if pending:
    record(process(pending[0]), 1)  # the first one alone: it writes the schema and shows the timing
    rest = pending[1:]
    if rest and N_WORKERS > 1:
        try:
            with mp.get_context("fork").Pool(N_WORKERS) as pool:
                for n, res in enumerate(pool.imap_unordered(process, rest, chunksize=4), 2):
                    record(res, n)
        except Exception as e:  # e.g. no fork on this platform: carry on one at a time
            note("parallel run failed; continuing one at a time", error=repr(e))
            for n, t in enumerate([t for t in rest if not is_done(*t)], 2):
                record(process(t), n)
    else:
        for n, t in enumerate(rest, 2):
            record(process(t), n)
flush(final=True)
note("saved to BMLL storage", day_files=len(UPLOADED), not_saved=sum(1 for p in DAYS.glob("*") if p.name not in UPLOADED))
''')

md("## Package: all parent orders, a summary, and the zip")
code(r'''
# only this plan's days (storage may also hold pilot days or days from an earlier plan)
files = [f["parents"] for f in (day_files(*t[:3]) for t in PLAN) if f["parents"].exists() and f["stats"].exists()]
import pyarrow as pa
import pyarrow.parquet as pq

T_ = pa.concat_tables([pq.read_table(p) for p in files], promote_options="default").to_pandas() if files else pd.DataFrame()
if len(T_):
    T_.to_parquet(OUT / "tca_targets.parquet", index=False, compression="zstd")
    S_ = (T_.groupby(["start_min", "pct_adv30_plan"])
            .agg(n=("is_bps", "size"), is_bps=("is_bps", "mean"), is_sd=("is_bps", "std"),
                 crossing_bps=("crossing_bps", "mean"), drift_bps=("drift_bps", "mean"),
                 drift_sd=("drift_bps", "std"), beyond_depth=("beyond_depth_frac", "mean"))
            .reset_index())
    S_.to_csv(OUT / "tca_targets_summary.csv", index=False)
    print(S_.round(3).to_string(index=False))
stats = [json.loads(f["stats"].read_text()) for f in (day_files(*t[:3]) for t in PLAN) if f["stats"].exists()]
fails = [r for r in LOG if r["kind"].endswith("FAILED")]
(OUT / "run_log.json").write_text(json.dumps({"log": LOG, "days": stats, "settings": {
    "START_MIN": START_MIN, "PCT_ADV30": PCT_ADV30, "LAST_CHILD_MIN": LAST_CHILD_MIN, "MAX_LEVELS": MAX_LEVELS,
    "PRICE_BAND": PRICE_BAND, "DEFAULT_LIT_SHARE": DEFAULT_LIT_SHARE,
    "TARGET_VERSION": TARGET_VERSION}}, indent=1, default=str))
note("summary", ticker_days=len(stats), parent_orders=len(T_), failed=len(fails),
     median_book_agree=float(np.median([s["book_agree_share"] for s in stats])) if stats else None)

ZIP = Path("simp_tca_target.zip")
with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as z:
    for name in ("tca_targets.parquet", "tca_targets_summary.csv", "run_log.json", "l3_schema.json"):
        if (OUT / name).exists():  # the parquet is compressed already: store it as is
            z.write(OUT / name, f"simp_tca_l3/{name}",
                    compress_type=zipfile.ZIP_STORED if name.endswith(".parquet") else zipfile.ZIP_DEFLATED)
try:
    remote_put(ZIP, "out")
except Exception as e:
    note("zip not copied to BMLL storage", error=repr(e)[:200])
note("done: download this file", zip=str(ZIP.resolve()), mb=round(ZIP.stat().st_size / 1e6, 2))
''')

nb = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                                   "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}
Path(sys.argv[1]).write_text(json.dumps(nb, indent=1))
print("wrote", sys.argv[1], len(cells), "cells")
