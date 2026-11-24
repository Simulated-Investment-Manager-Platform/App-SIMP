"""TCA regression data: start-to-close features, the Lab's slippage target, and the joined dataset
(docs/tca-regression.md).

An order starts at the beginning of 30-minute bucket ``b`` (09:30 New York = 0) and is worked to the
close. Its features are known before it starts:

==============================  ===============================================================
hist_stc_vol_bps                sqrt(mean over the previous ``WINDOW`` sessions of the realised
                                variance of the mid from the start of bucket b to the close)
                                x 1e4. Realised variance = sum over buckets k >= b of
                                ln(mid_close_k / mid_open_k)^2 (BMLL 30-minute midpoints)
hist_stc_vol_pk_bps             the same with Parkinson's high-low estimator per bucket
hist_stc_spread_bps             mean over the previous sessions of the time-weighted relative
                                spread (BMLL ``Spread|RelTWA``) averaged over buckets k >= b
hist_stc_volume_frac            mean over the previous sessions of the share of the day's
                                continuous volume on the primary venue traded in buckets k >= b
adv30                           mean daily volume over the previous 30 sessions (today excluded)
pct_adv30                       quantity / adv30
participation_stc               quantity / (hist_stc_volume_frac x adv30)
==============================  ===============================================================

BMLL keeps 30-minute history from 2025-01-01 only, so the start-to-close features exist from about
mid-February 2025 (``MIN_DAYS`` sessions in). The target (``is_bps``) comes from notebook
``research/tca_model/01_tca_target_from_l3.ipynb``, run in the BMLL Data Lab.
"""

from __future__ import annotations

import io
import math
import zipfile
from datetime import date
from pathlib import Path

import polars as pl

from simp.data.lake.store import Lake

N_BUCKETS = 13
WINDOW = 30
MIN_DAYS = 10
LN2_4 = 4.0 * math.log(2.0)
KEY = ["permno", "date"]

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


def bucket_paths(book: pl.DataFrame) -> pl.DataFrame | None:
    """``derived/book_30m`` -> one row per permno, date and start bucket b with what happened from the
    start of b to the close that day: realised variance, mean spread, and the share of the day's volume.
    None when the 30-minute data has no midpoints (a pull from before they were added)."""
    if not {"mid_open", "mid_close", "spread_bps"} <= set(book.columns):
        return None
    has_hl = {"mid_high", "mid_low"} <= set(book.columns)
    df = book.filter(
        pl.col("bucket").is_between(0, N_BUCKETS - 1) & (pl.col("mid_open") > 0) & (pl.col("mid_close") > 0)
    ).sort("permno", "date", "bucket")
    vol = pl.col("exec_bid").fill_null(0.0) + pl.col("exec_ask").fill_null(0.0)
    df = df.with_columns(
        (pl.col("mid_close") / pl.col("mid_open")).log().pow(2).alias("_rv"),
        (
            ((pl.col("mid_high") / pl.col("mid_low")).log().pow(2) / LN2_4)
            if has_hl
            else pl.lit(None, dtype=pl.Float64)
        ).alias("_pk"),
        pl.col("spread_bps").fill_nan(None).alias("_sp"),
        vol.alias("_v"),
    )
    g = ["permno", "date"]
    out = df.select(
        "permno",
        "date",
        "bucket",
        pl.col("_rv").fill_null(0.0).cum_sum(reverse=True).over(g).alias("rv_after"),
        pl.col("_pk").fill_null(0.0).cum_sum(reverse=True).over(g).alias("pk_after"),
        (
            pl.col("_sp").fill_null(0.0).cum_sum(reverse=True).over(g)
            / pl.col("_sp").is_not_null().cast(pl.Float64).cum_sum(reverse=True).over(g)
        ).alias("spread_after"),
        (pl.col("_v").cum_sum(reverse=True).over(g) / pl.col("_v").sum().over(g)).alias("vol_frac_after"),
        pl.len().over(g).alias("buckets_that_day"),
    )
    if not has_hl:
        out = out.with_columns(pl.lit(None, dtype=pl.Float64).alias("pk_after"))
    # a day with only a few buckets (data gap) would understate what remains: half-days have 7
    return out.filter(pl.col("buckets_that_day") >= 7).with_columns(pl.col("vol_frac_after").fill_nan(None))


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
        "permno", "date", "volume", "adv20", "adv60", "spread_bps", "vol_intraday", "sweep_100k_bps"
    )
    dsf = lake.read(snapshot, "crsp", "dsf_v2").select(
        "permno", pl.col("dlycaldt").alias("date"), "dlyprc", "dlyret", "dlycap"
    )
    g = "permno"
    df = md.join(dsf, on=KEY, how="left").sort(KEY)
    return df.select(
        "permno",
        "date",
        pl.col("volume").shift(1).rolling_mean(30, min_samples=15).over(g).alias("adv30"),
        "adv20",
        "adv60",
        (pl.col("dlyret").shift(1).rolling_std(20, min_samples=10).over(g) * 1e4).alias("sigma_cc_20d_bps"),
        (pl.col("vol_intraday").shift(1).over(g) * 1e4).alias("vol_intraday_lag1_bps"),
        pl.col("spread_bps").shift(1).over(g).alias("spread_bps_lag1"),
        pl.col("sweep_100k_bps").shift(1).over(g).alias("sweep_100k_bps_lag1"),
        pl.col("dlyprc").abs().shift(1).over(g).alias("price_lag1"),
        pl.col("dlycap").shift(1).over(g).alias("mcap_lag1"),
        pl.col("dlyret").shift(1).over(g).alias("ret_lag1"),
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
    paths = bucket_paths(book)
    if paths is None:
        raise LookupError(
            "the 30-minute data has no midpoints / relative spread: re-run puller.py --fill --fill-30m "
            "(it now pulls Open/High/Low/Close|Midpoint and Spread|RelTWA), register-bmll, then data pull"
        )
    hist = historic(paths)
    return hist.join(daily(lake, snapshot), on=KEY, how="left").with_columns(
        (pl.col("hist_stc_volume_frac") * pl.col("adv30")).alias("hist_stc_volume")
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
    out = targets.join(f, on=["permno", "date", "start_bucket"], how="left")
    return out.with_columns(
        (pl.col("qty") / pl.col("adv30")).alias("pct_adv30"),
        (pl.col("qty") / pl.col("hist_stc_volume")).alias("participation_stc"),
        (pl.col("hist_stc_spread_bps") / pl.col("hist_stc_vol_bps")).alias("spread_over_vol"),
        (pl.col("is_bps") / pl.col("hist_stc_vol_bps")).alias("is_over_vol"),
        pl.col("hist_stc_vol_bps").is_not_null().alias("has_stc_history"),
    ).sort("date", "permno", "start_bucket", "side", "pct_adv30_plan")


def lab_plan(
    md: object,
    smap: pl.DataFrame,
    start: date,
    end: date,
    n_names: int,
    n_days: int,
    seed: int = 11,
) -> pl.DataFrame:
    """Ticker-days for the Lab target notebook: the fill sample's strata (tick-constrained or not x ADV),
    with each day's ADV30 so the notebook can size its parent orders as a share of it."""
    import numpy as np

    from simp.data.fill_sample import sample_plan
    from simp.data.market import MarketData

    assert isinstance(md, MarketData)
    plan = sample_plan(md, smap, start, end, n_names, n_days, None, seed)
    if plan.height == 0:
        return plan.with_columns(pl.lit(None, dtype=pl.Float64).alias("adv30"))
    col = {int(p): j for j, p in enumerate(md.permnos)}
    adv30 = []
    for p, d in plan.select("permno", "date").iter_rows():
        i, j = md.cal.index(d), col[int(p)]
        v = md.volume[max(i - 30, 0) : i, j]
        v = v[np.isfinite(v)]
        adv30.append(round(float(v.mean())) if len(v) >= 15 else None)
    return plan.with_columns(pl.Series("adv30", adv30, dtype=pl.Float64)).drop_nulls("adv30")
