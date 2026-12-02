"""TCA regression data: start-to-close features, the Lab's slippage target, and the joined dataset
(docs/tca-regression.md).

An order starts at the beginning of 30-minute bucket ``b`` (09:30 New York = 0) and is worked to the
close. Its features are known before it starts:

==============================  ===============================================================
hist_stc_vol_bps                sqrt(mean over the previous ``WINDOW`` sessions of the realised
                                variance of the mid from the start of bucket b to the close)
                                x 1e4. Realised variance = sum over buckets k >= b of
                                ln(mid_close_k / mid_open_k)^2 (BMLL 30-minute midpoints). If
                                bucket 0 (09:30-10:00) has no midpoints, its term is
                                ln(mid_open_1 / opening price)^2
hist_stc_vol_pk_bps             the same with Parkinson's high-low estimator per bucket
hist_stc_spread_bps             mean over the previous sessions of the time-weighted relative
                                spread (BMLL ``Spread|RelTWA``) averaged over buckets k >= b
                                that have one
hist_stc_volume_frac            mean over the previous sessions of the share of the day's
                                continuous volume on the primary venue traded in buckets k >= b
adv30                           mean daily consolidated volume (CRSP) over the previous 30
                                sessions, today excluded: what the Lab plan sizes orders on
adv30_lit                       the same with BMLL's lit (addressable) volume, about half
pct_adv30                       quantity / adv30
participation_stc               quantity / hist_stc_volume, the consolidated volume expected
                                from the start to 15:59 = hist_stc_volume_frac x adv30 x
                                (1 - close_auction_share30, the closing auction's share)
==============================  ===============================================================

BMLL's 30-minute book metrics (midpoints, spreads, depth) start 2026-03-02 (volumes go back to
2025-01-01), so the start-to-close features exist from mid-March 2026 (``MIN_DAYS`` sessions in).
The target (``is_bps``) comes from notebook
``research/tca_model/01_tca_target_from_l3_fast_v2.ipynb``, run in the BMLL Data Lab.
"""

from __future__ import annotations

import io
import math
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

import polars as pl

from simp.data.lake.store import Lake

N_BUCKETS = 13
WINDOW = 30
MIN_DAYS = 10
LN2_4 = 4.0 * math.log(2.0)
KEY = ["permno", "date"]
STALE_BUCKET0_SHARE = 0.02  # the opening half hour has ~10-20% of a day's continuous volume

# columns notebook 01 (research/tca_model) writes per simulated parent order
TARGET_COLUMNS = {
    "ticker": pl.Utf8,
    "mic": pl.Utf8,
    "permno": pl.Int64,
    "date": pl.Date,
    "start_bucket": pl.Int64,
    "start_min": pl.Int64,
    "side": pl.Utf8,
    "pct_adv30_plan": pl.Float64,
    "qty": pl.Float64,
    "is_bps": pl.Float64,
}


def bucket_paths(book: pl.DataFrame, opens: pl.DataFrame | None = None) -> pl.DataFrame | None:
    """``derived/book_30m`` -> one row per permno, date and start bucket b with what happened from the
    start of b to the close that day: realised variance, mean spread, and the share of the day's volume.
    ``opens`` (permno, date, open_px) fills bucket 0's variance where BMLL has no midpoints for it.
    None when the 30-minute data has no midpoints (a pull from before they were added)."""
    if not {"mid_open", "mid_close", "spread_bps"} <= set(book.columns):
        return None
    has_hl = {"mid_high", "mid_low"} <= set(book.columns)
    g = ["permno", "date"]
    df = book.filter(pl.col("bucket").is_between(0, N_BUCKETS - 1)).sort("permno", "date", "bucket")
    if opens is not None:
        df = df.join(opens.select("permno", "date", "open_px"), on=g, how="left")
    else:
        df = df.with_columns(pl.lit(None, dtype=pl.Float64).alias("open_px"))
    ok = (pl.col("mid_open") > 0) & (pl.col("mid_close") > 0)
    rv = pl.when(ok).then((pl.col("mid_close") / pl.col("mid_open")).log().pow(2))
    # bucket 0 without midpoints: the move from the opening price to bucket 1's opening mid
    first = pl.col("mid_open").shift(-1).over(g)
    rv0 = pl.when((pl.col("bucket") == 0) & (pl.col("open_px") > 0) & (first > 0)).then(
        (first / pl.col("open_px")).log().pow(2)
    )
    pk = (
        pl.when(ok & (pl.col("mid_high") > 0) & (pl.col("mid_low") > 0)).then(
            (pl.col("mid_high") / pl.col("mid_low")).log().pow(2) / LN2_4
        )
        if has_hl
        else pl.lit(None, dtype=pl.Float64)
    )
    vol = pl.col("exec_bid").fill_null(0.0) + pl.col("exec_ask").fill_null(0.0)
    has_depth = {"depth_bid1", "depth_ask1"} <= set(df.columns)
    depth = (
        pl.when((pl.col("depth_bid1") > 0) & (pl.col("depth_ask1") > 0)).then(
            (pl.col("depth_bid1") + pl.col("depth_ask1")) / 2
        )
        if has_depth
        else pl.lit(None, dtype=pl.Float64)
    )
    dels = (
        pl.col("del_bid").fill_null(0.0) + pl.col("del_ask").fill_null(0.0)
        if {"del_bid", "del_ask"} <= set(df.columns)
        else pl.lit(None, dtype=pl.Float64)
    )
    df = df.with_columns(
        depth.alias("_dp"),
        dels.alias("_del"),
        rv.fill_null(rv0).alias("_rv"),
        pk.fill_null(rv.fill_null(rv0)).alias("_pk"),
        pl.when(ok).then(pl.col("spread_bps").fill_nan(None)).alias("_sp"),
        vol.alias("_v"),
        ok.alias("_ok"),
    )
    out = df.select(
        "permno",
        "date",
        "bucket",
        # a start bucket whose own variance is unknown has no path that day (it would understate it)
        pl.when(pl.col("_rv").is_not_null())
        .then(pl.col("_rv").fill_null(0.0).cum_sum(reverse=True).over(g))
        .alias("rv_after"),
        pl.when(pl.col("_rv").is_not_null())
        .then(pl.col("_pk").fill_null(0.0).cum_sum(reverse=True).over(g))
        .alias("pk_after"),
        (
            pl.col("_sp").fill_null(0.0).cum_sum(reverse=True).over(g)
            / pl.col("_sp").is_not_null().cast(pl.Float64).cum_sum(reverse=True).over(g)
        ).alias("spread_after"),
        (pl.col("_v").cum_sum(reverse=True).over(g) / pl.col("_v").sum().over(g)).alias("vol_frac_after"),
        # shares at the touch (mean of the two sides, BMLL LiquidityAroundBBO) averaged over buckets k >= b
        (
            pl.col("_dp").fill_null(0.0).cum_sum(reverse=True).over(g)
            / pl.col("_dp").is_not_null().cast(pl.Float64).cum_sum(reverse=True).over(g)
        ).alias("depth_after"),
        # cancelled over executed volume at the venue from the start of b to the close
        (pl.col("_del").cum_sum(reverse=True).over(g) / pl.col("_v").cum_sum(reverse=True).over(g)).alias(
            "cancel_after"
        ),
        pl.col("_ok").sum().over(g).alias("buckets_that_day"),
    )
    if not has_hl:
        out = out.with_columns(pl.lit(None, dtype=pl.Float64).alias("pk_after"))
    # a day with only a few buckets with midpoints (data gap) would understate what remains: half-days
    # have 7 buckets, 6 of them after bucket 0
    return out.filter(pl.col("buckets_that_day") >= 6).with_columns(
        pl.col("vol_frac_after").fill_nan(None),
        pl.col("spread_after").fill_nan(None),
        pl.col("depth_after").fill_nan(None),
        pl.when(pl.col("cancel_after").is_finite()).then(pl.col("cancel_after")).alias("cancel_after"),
    )


def historic(paths: pl.DataFrame, window: int = WINDOW, min_days: int = MIN_DAYS) -> pl.DataFrame:
    """Start-to-close features per permno, date and start bucket from the previous ``window`` sessions
    with 30-minute data (the order's own day excluded)."""
    g = ["permno", "bucket"]

    def prev(c: str) -> pl.Expr:
        return pl.col(c).shift(1).rolling_mean(window, min_samples=min_days).over(g)

    df = paths.sort("permno", "bucket", "date")
    return df.select(
        "permno",
        "date",
        "bucket",
        (prev("rv_after").sqrt() * 1e4).alias("hist_stc_vol_bps"),
        (prev("pk_after").sqrt() * 1e4).alias("hist_stc_vol_pk_bps"),
        prev("spread_after").alias("hist_stc_spread_bps"),
        prev("vol_frac_after").alias("hist_stc_volume_frac"),
        (prev("depth_after") if "depth_after" in paths.columns else pl.lit(None, dtype=pl.Float64)).alias(
            "hist_stc_depth_shares"
        ),
        (prev("cancel_after") if "cancel_after" in paths.columns else pl.lit(None, dtype=pl.Float64)).alias(
            "hist_stc_cancel_ratio"
        ),
        pl.col("rv_after")
        .shift(1)
        .is_not_null()
        .cast(pl.Int64)
        .rolling_sum(window, min_samples=1)
        .over(g)
        .alias("hist_days"),
        # what happened that day (for checks, not features: known only after the close)
        (pl.col("rv_after").sqrt() * 1e4).alias("realised_stc_vol_bps"),
        pl.col("spread_after").alias("realised_stc_spread_bps"),
    )


def daily(lake: Lake, snapshot: str) -> pl.DataFrame:
    """Daily features per permno and date, every one known before the session opens."""
    md = lake.read(snapshot, "derived", "market_daily").select(
        "permno",
        "date",
        "volume",
        "adv20",
        "adv60",
        "spread_bps",
        "vol_intraday",
        "sweep_100k_bps",
        "auction_volume",
    )
    dsf = lake.read(snapshot, "crsp", "dsf_v2").select(
        "permno", pl.col("dlycaldt").alias("date"), "dlyprc", "dlyret", "dlycap", "dlyvol"
    )
    g = "permno"
    df = md.join(dsf, on=KEY, how="left").sort(KEY)
    return df.select(
        "permno",
        "date",
        # consolidated (CRSP) volume, as the Lab plan (simp.data.market's volume): includes off-exchange
        pl.col("dlyvol").cast(pl.Float64).shift(1).rolling_mean(30, min_samples=15).over(g).alias("adv30"),
        pl.col("volume").shift(1).rolling_mean(30, min_samples=15).over(g).alias("adv30_lit"),
        pl.col("adv20").alias("adv20_lit"),
        pl.col("adv60").alias("adv60_lit"),
        (pl.col("dlyret").shift(1).rolling_std(20, min_samples=10).over(g) * 1e4).alias("sigma_cc_20d_bps"),
        (pl.col("vol_intraday").shift(1).over(g) * 1e4).alias("vol_intraday_lag1_bps"),
        pl.col("spread_bps").shift(1).over(g).alias("spread_bps_lag1"),
        pl.col("sweep_100k_bps").shift(1).over(g).alias("sweep_100k_bps_lag1"),
        pl.col("dlyprc").abs().shift(1).over(g).alias("price_lag1"),
        pl.col("dlycap").shift(1).over(g).alias("mcap_lag1"),
        pl.col("dlyret").shift(1).over(g).alias("ret_lag1"),
        (pl.col("auction_volume") / pl.col("dlyvol").cast(pl.Float64))
        .clip(0.0, 1.0)
        .shift(1)
        .rolling_mean(30, min_samples=15)
        .over(g)
        .alias("close_auction_share30"),
    )


def features(lake: Lake, snapshot: str) -> pl.DataFrame:
    """Every permno x date x start bucket with start-to-close history, joined with the daily features.
    Raises if the snapshot's 30-minute data lacks midpoints (pull it again: docs/tca-regression.md)."""
    try:
        book = lake.read(snapshot, "derived", "book_30m")
    except Exception as e:  # noqa: BLE001 - no 30-minute data in this snapshot
        raise LookupError(
            "this snapshot has no 30-minute data: run puller.py --fill --fill-30m, register-bmll, then data pull"
        ) from e
    opens = (
        lake.read(snapshot, "derived", "market_daily")
        .select("permno", "date", "open_auction_price")
        .join(
            lake.read(snapshot, "crsp", "dsf_v2").select(
                "permno", pl.col("dlycaldt").alias("date"), "dlyopen"
            ),
            on=KEY,
            how="left",
        )
        .select("permno", "date", pl.coalesce("open_auction_price", pl.col("dlyopen").abs()).alias("open_px"))
    )
    paths = bucket_paths(book, opens)
    if paths is None:
        raise LookupError(
            "the 30-minute data has no midpoints / relative spread: re-run puller.py --fill --fill-30m "
            "(it now pulls Open/High/Low/Close|Midpoint and Spread|RelTWA), register-bmll, then data pull"
        )
    # data pulled before the puller read BMLL's stamps as bucket ends is one bucket late: its bucket 0
    # is the pre-open (well under 1% of the day's volume) and 15:30-16:00 is missing
    v0 = paths.filter(pl.col("bucket") == 1).select((1 - pl.col("vol_frac_after")).median()).item()
    if v0 is not None and v0 < STALE_BUCKET0_SHARE:
        raise LookupError(
            f"book_30m's 09:30-10:00 bucket holds {v0:.1%} of the day's volume: the 30-minute data was pulled "
            "before the bucket-stamp fix. Re-run puller.py --fill --fill-30m, register-bmll, then data pull"
        )
    hist = historic(paths)
    return hist.join(daily(lake, snapshot), on=KEY, how="left").with_columns(
        # consolidated volume expected from the start to 15:59: ADV30 without the closing auction, times
        # the share of the continuous volume that trades after the start
        (
            pl.col("hist_stc_volume_frac")
            * pl.col("adv30")
            * (1.0 - pl.col("close_auction_share30").fill_null(0.0))
        ).alias("hist_stc_volume")
    )


def read_targets(path: Path) -> pl.DataFrame:
    """Notebook 01's ``tca_targets.parquet``, from its zip or the parquet itself."""
    path = Path(path)
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.endswith("tca_targets.parquet")]
            if not names:
                raise LookupError(f"{path} has no tca_targets.parquet (is it simp_tca_target.zip?)")
            df = pl.read_parquet(io.BytesIO(z.read(names[0])))
    else:
        df = pl.read_parquet(path)
    miss = [c for c in TARGET_COLUMNS if c not in df.columns]
    if miss:
        raise LookupError(f"targets lack {miss}")
    return df.with_columns(
        pl.col("date").cast(pl.Utf8).str.slice(0, 10).str.to_date(),
        *[pl.col(c).cast(t) for c, t in TARGET_COLUMNS.items() if c != "date"],
    )


def dataset(targets: pl.DataFrame, feats: pl.DataFrame) -> pl.DataFrame:
    """One row per simulated parent order: its features (as of before it starts) and its slippage."""
    f = feats.rename({"bucket": "start_bucket"})
    if "adv30" in targets.columns:  # the ADV30 the Lab sized the orders on (should equal the features')
        targets = targets.rename({"adv30": "adv30_plan"})
    out = targets.join(f, on=["permno", "date", "start_bucket"], how="left")
    return out.with_columns(
        (pl.col("qty") / pl.col("adv30")).alias("pct_adv30"),
        (pl.col("qty") / pl.col("hist_stc_volume")).alias("participation_stc"),
        (pl.col("hist_stc_spread_bps") / pl.col("hist_stc_vol_bps")).alias("spread_over_vol"),
        (pl.col("is_bps") / pl.col("hist_stc_vol_bps")).alias("is_over_vol"),
        pl.col("hist_stc_vol_bps").is_not_null().alias("has_stc_history"),
        # the venue's book held only far-off placeholder quotes on a side (BMLL's own best prices 50-90% apart
        # on some days): no algorithm would trade into it, so these orders are left out of fits
        (
            (
                pl.col("arrival_spread_bps")
                > pl.max_horizontal(10 * pl.col("hist_stc_spread_bps"), pl.lit(100.0))
            )
            | (
                pl.col("realised_spread_bps")
                > pl.max_horizontal(5 * pl.col("hist_stc_spread_bps"), pl.lit(50.0))
            )
        )
        .fill_null(False)
        .alias("wide_quotes")
        if {"arrival_spread_bps", "realised_spread_bps"} <= set(targets.columns)
        else pl.lit(False).alias("wide_quotes"),
    ).sort("date", "permno", "start_bucket", "side", "pct_adv30_plan")


def lab_plan(
    md: object,
    smap: pl.DataFrame,
    start: date,
    end: date,
    n_names: int | None = None,
    n_days: int | None = None,
    eligible: pl.DataFrame | None = None,
    venue_share: pl.DataFrame | None = None,
    reference: pl.DataFrame | None = None,
    seed: int = 11,
) -> pl.DataFrame:
    """Ticker-days for the Lab target notebook. Names: every candidate (S&P members with data in the
    window) with an eligible session, or, with ``n_names``, an equal number per tick-size x ADV stratum
    drawn at random. Days: every eligible session of each name (``eligible``: permno, date with
    start-to-close history; every session with a price when None), or ``n_days`` drawn per name.
    Each row carries what the notebook needs: the listing's FIGI and BMLL ticker on that date (the Lab
    looks the security up by FIGI, then by ticker), the ADV30 (consolidated, CRSP) it sizes orders on,
    and the listing venue's share of lit volume (``derived/venue_share``). Rows come in a seeded random
    order, so a run stopped part-way is still a random sample."""
    import numpy as np

    from simp.data.fill_sample import STRATA, strata
    from simp.data.market import MarketData

    assert isinstance(md, MarketData)
    i0, i1, cand, stratum, ticks, _ = strata(md, start, end)
    sessions = list(range(max(i0, 30), i1 + 1))
    ok: dict[int, set[date]] | None = None
    if eligible is not None:
        ok = {}
        for p, d in eligible.select("permno", "date").unique().iter_rows():
            ok.setdefault(int(p), set()).add(d)

    def days_of(j: int) -> list[int]:
        p = int(md.permnos[j])
        return [
            i
            for i in sessions
            if np.isfinite(md.prc[i, j]) and (ok is None or md.sessions[i] in ok.get(p, ()))
        ]

    rng = np.random.default_rng(seed)
    need = max(n_days or 1, 1)
    picked: list[tuple[int, list[int]]] = []
    per = max((n_names or 0) // len(STRATA), 1)
    for st in STRATA:
        js = [int(j) for j in cand if stratum[int(j)] == st]
        rng.shuffle(js)
        got = 0
        for j in js:
            ds = days_of(j)
            if len(ds) < need:
                continue
            if n_days:
                ds = sorted(int(i) for i in rng.choice(ds, size=n_days, replace=False))
            picked.append((j, ds))
            got += 1
            if n_names and got == per:
                break
    lit: dict[tuple[int, str], float] = {}
    if venue_share is not None:
        dark = {
            int(p): float(s)
            for p, s in venue_share.filter(pl.col("venue") == "DARK").select("permno", "share").iter_rows()
        }
        for p, v, s in venue_share.select("permno", "venue", "share").iter_rows():
            if v != "DARK" and s is not None and dark.get(int(p), 0.0) < 1:
                lit[(int(p), str(v))] = float(s) / (1.0 - dark.get(int(p), 0.0))
    by_p: dict[int, list[dict[str, Any]]] = {}
    for x in smap.select(
        "permno", "listing_id", "ticker", "opol", "figi", "valid_from", "valid_to"
    ).to_dicts():
        by_p.setdefault(int(x["permno"]), []).append(x)
    ref_t: dict[int, list[dict[str, Any]]] = {}
    if reference is not None:
        cols = [c for c in ("ListingId", "Ticker", "ValidFrom", "ValidTo") if c in reference.columns]
        for x in reference.select(cols).to_dicts():
            ref_t.setdefault(int(x["ListingId"]), []).append(x)

    def on(d: date, x: dict[str, Any], lo: str, hi: str) -> bool:
        a, b = (v.date() if isinstance(v, datetime) else v for v in (x.get(lo), x.get(hi)))
        return (a is None or a <= d) and (b is None or d <= b)

    rows: list[dict[str, Any]] = []
    for j, ds in picked:
        p = int(md.permnos[j])
        for i in ds:
            d = md.sessions[i]
            v = md.volume[i - 30 : i, j]
            v = v[np.isfinite(v)]
            if len(v) < 15:
                continue
            r: dict[str, Any] | None = next(
                (x for x in by_p.get(p, []) if x["ticker"] and on(d, x, "valid_from", "valid_to")), None
            )
            mic = r["opol"] if r and r["opol"] else md.primary[j]
            lid = int(r["listing_id"]) if r and r["listing_id"] is not None else None
            bt = next(
                (
                    x["Ticker"]
                    for x in ref_t.get(lid or -1, [])
                    if x.get("Ticker") and on(d, x, "ValidFrom", "ValidTo")
                ),
                None,
            )
            rows.append(
                {
                    "ticker": r["ticker"] if r else md.tickers[j],
                    "mic": mic,
                    "date": d,
                    "permno": p,
                    "listing_id": lid,
                    "figi": r["figi"] if r else None,
                    "bmll_ticker": bt,
                    "stratum": stratum[j],
                    "spread_ticks": round(float(ticks[j]), 3),
                    "adv30": float(round(float(v.mean()))),
                    "venue_share": lit.get((p, mic)),
                }
            )
    schema = {
        "ticker": pl.Utf8, "mic": pl.Utf8, "date": pl.Date, "permno": pl.Int64, "listing_id": pl.Int64,
        "figi": pl.Utf8, "bmll_ticker": pl.Utf8, "stratum": pl.Utf8, "spread_ticks": pl.Float64,
        "adv30": pl.Float64, "venue_share": pl.Float64,
    }  # fmt: skip
    out = pl.DataFrame(rows, schema=schema)
    return out.with_columns(pl.Series("_o", rng.permutation(out.height))).sort("_o").drop("_o")


# ------------------------------------------------------------------ model inputs
# Feature -> monotone constraint (+1: the cost can only rise with it). The notebooks train on exactly these
# columns and SIMP predicts from them (simp.analytics.tca_models), so the two cannot drift apart.
MODEL_FEATURES: dict[str, int] = {
    "log_pct_adv30": 1,
    "log_participation": 1,
    "hist_stc_spread_bps": 1,
    "log_child_over_depth": 1,
    "start_bucket": 0,
    "hist_stc_vol_bps": 0,
    "hist_stc_vol_pk_bps": 0,
    "hist_stc_volume_frac": 0,
    "log_depth_usd": 0,
    "hist_stc_cancel_ratio": 0,
    "spread_ticks": 0,
    "spread_bps_lag1": 0,
    "sweep_100k_bps_lag1": 0,
    "vol_intraday_lag1_bps": 0,
    "sigma_cc_20d_bps": 0,
    "log_price": 0,
    "log_mcap": 0,
    "log_adv30_usd": 0,
    "close_auction_share30": 0,
    "is_nyse": 0,
    "is_buy": 0,
}
# Models on daily inputs only: everything here exists from 2022 (CRSP, BMLL daily), so they price orders on any
# date, where MODEL_FEATURES need the 30-minute history (from 2026-03-16). The time of day enters as the start bucket.
DAILY_FEATURES: dict[str, int] = {
    "log_pct_adv30": 1,
    "spread_bps_lag1": 1,
    "sweep_100k_bps_lag1": 1,
    "start_bucket": 0,
    "vol_intraday_lag1_bps": 0,
    "sigma_cc_20d_bps": 0,
    "spread_ticks_lag1": 0,
    "log_price": 0,
    "log_mcap": 0,
    "log_adv30_usd": 0,
    "close_auction_share30": 0,
    "is_nyse": 0,
    "is_buy": 0,
}
# inputs that need the 30-minute start-to-close history: a model reading any of them has no estimate before it
HISTORY_INPUTS = {
    "log_participation",
    "hist_stc_spread_bps",
    "log_child_over_depth",
    "hist_stc_vol_bps",
    "hist_stc_vol_pk_bps",
    "hist_stc_volume_frac",
    "log_depth_usd",
    "hist_stc_cancel_ratio",
    "spread_ticks",
    "participation_stc",
    "half_spread",
}
# columns the formula models read besides the features
FORMULA_INPUTS = ["qty", "pct_adv30", "participation_stc", "adv20_lit", "half_spread"]
LAST_CHILD_MIN = 389  # 15:59: the replayed TWAP's last child


def design_matrix(df: pl.DataFrame) -> pl.DataFrame:
    """Model inputs from a table with an order's ``qty``, ``side``, ``mic`` and ``start_bucket`` joined to
    :func:`features` (``dataset`` rows, or SIMP's orders): ``MODEL_FEATURES``, ``DAILY_FEATURES`` (those not in
    the first) and ``FORMULA_INPUTS``, Float64, nulls left as nulls (each model fills its own)."""
    minutes_left = LAST_CHILD_MIN - pl.max_horizontal(pl.col("start_bucket") * 30, pl.lit(1))
    for c in ("hist_stc_volume", "hist_stc_spread_bps", "hist_stc_depth_shares", "spread_bps_lag1"):
        if c not in df.columns:  # orders with no 30-minute history (or tables without them)
            df = df.with_columns(pl.lit(None, dtype=pl.Float64).alias(c))
    x = df.with_columns(
        (pl.col("qty") / pl.col("adv30")).alias("pct_adv30"),
        (pl.col("qty") / pl.col("hist_stc_volume")).alias("participation_stc"),
        (pl.col("hist_stc_spread_bps") / 2).alias("half_spread"),
    ).with_columns(
        pl.col("pct_adv30").log().alias("log_pct_adv30"),
        pl.col("participation_stc").log().alias("log_participation"),
        (pl.col("qty") / minutes_left / pl.col("hist_stc_depth_shares")).log().alias("log_child_over_depth"),
        (pl.col("hist_stc_depth_shares") * pl.col("price_lag1")).log().alias("log_depth_usd"),
        (pl.col("hist_stc_spread_bps") * pl.col("price_lag1") / 100).alias(
            "spread_ticks"
        ),  # bps x $ / 1e4 / $0.01
        (pl.col("spread_bps_lag1") * pl.col("price_lag1") / 100).alias("spread_ticks_lag1"),
        pl.col("price_lag1").log().alias("log_price"),
        pl.col("mcap_lag1").clip(1, None).log().alias("log_mcap"),
        (pl.col("adv30") * pl.col("price_lag1")).clip(1, None).log().alias("log_adv30_usd"),
        (pl.col("mic") == "XNYS").cast(pl.Float64).alias("is_nyse"),
        (pl.col("side") == "BUY").cast(pl.Float64).alias("is_buy"),
    )
    cols = list(dict.fromkeys([*MODEL_FEATURES, *DAILY_FEATURES, *FORMULA_INPUTS]))
    for c in cols:
        if c not in x.columns:
            x = x.with_columns(pl.lit(None, dtype=pl.Float64).alias(c))
    return x.select([pl.col(c).cast(pl.Float64).fill_nan(None) for c in cols])
