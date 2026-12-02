"""Data pulls: raw CRSP + BMLL into the lake, then derived datasets and a pinned snapshot."""

from __future__ import annotations

from datetime import date
from typing import Any

import polars as pl
import structlog

from simp.data.derived import (
    build_book_30m,
    build_fill_daily,
    build_mapping,
    build_market_daily,
    build_venue_share,
)
from simp.data.lake.store import Lake
from simp.errors import DataMissingError

log = structlog.get_logger(__name__)

DAILY = {
    ("crsp", "dsf_v2"): "dlycaldt",
    ("crsp", "dsp500"): "caldt",
    ("vendor", "sp500_tr"): "caldt",
    ("bmll", "daily_analytics"): "Date",
    ("bmll", "classified_trades"): "Date",
    ("bmll", "auction_imbalance"): "Date",
    ("bmll", "fill_behaviour"): "Date",
    ("bmll", "book_30m"): "Date",
    ("derived", "market_daily"): "date",
    ("derived", "fill_daily"): "date",
    ("derived", "book_30m"): "date",
}

SNAPSHOT_DATASETS = [
    ("crsp", "dsf_v2"),
    ("crsp", "stksecurityinfohist"),
    ("crsp", "stkdistributions"),
    ("crsp", "stkdelists"),
    ("crsp", "dsp500list_v2"),
    ("crsp", "dsp500"),
    ("vendor", "sp500_tr"),
    ("bmll", "reference_listing"),
    ("derived", "security_map"),
    ("derived", "market_daily"),
    ("derived", "venue_share"),
    ("derived", "fill_daily"),
    ("derived", "book_30m"),
]
# Datasets a snapshot includes only when they have been pulled (the run falls back without them).
OPTIONAL_DATASETS = [
    ("vendor", "sp500_tr"),
    ("bmll", "trades_plus_minute"),  # T2 tick replay
    ("derived", "fill_daily"),  # fill models (BMLL fill behaviour)
    ("derived", "book_30m"),  # fill models, time of day
]


def write_raw(
    lake: Lake, raw: dict[tuple[str, str], pl.DataFrame], label: str, args: dict[str, Any], sdk: str
) -> None:
    for (source, ds), df in raw.items():
        lake.write(
            source,
            ds,
            df,
            date_col=DAILY.get((source, ds)),
            query_args=args,
            sdk_version=sdk,
            data_label=label,
        )
        log.info("lake.write", source=source, dataset=ds, rows=df.height)


def build_derived(
    lake: Lake, raw: dict[tuple[str, str], pl.DataFrame], label: str, args: dict[str, Any]
) -> pl.DataFrame:
    res = build_mapping(raw)
    lake.write(
        "derived",
        "security_map",
        res.security_map,
        date_col=None,
        query_args=args,
        sdk_version="simp",
        data_label=label,
    )
    md = build_market_daily(raw, res.security_map)
    lake.write(
        "derived", "market_daily", md, date_col="date", query_args=args, sdk_version="simp", data_label=label
    )
    vs = build_venue_share(raw, res.security_map)
    lake.write(
        "derived", "venue_share", vs, date_col=None, query_args=args, sdk_version="simp", data_label=label
    )
    for name, frame in (
        ("fill_daily", build_fill_daily(raw, res.security_map)),
        ("book_30m", build_book_30m(raw, res.security_map)),
    ):
        if frame is not None:
            lake.write(
                "derived", name, frame, date_col="date", query_args=args, sdk_version="simp", data_label=label
            )
            log.info("lake.write", source="derived", dataset=name, rows=frame.height)
    q = lake.root / "derived" / "security_map" / "review_queue.parquet"
    res.review_queue.write_parquet(q)
    return res.review_queue


def pull_synthetic(lake: Lake, seed: int) -> str:
    from simp.data.synthetic.generator import generate

    w = generate(seed)
    args = {"generator": "simp.data.synthetic", "seed": seed}
    write_raw(lake, w.tables, "SYNTHETIC", args, "simp-synthetic-1")
    build_derived(lake, w.tables, "SYNTHETIC", args)
    return lake.create_snapshot(SNAPSHOT_DATASETS)


def _latest(lake: Lake, source: str, dataset: str) -> pl.DataFrame | None:
    m = lake.latest_manifest(source, dataset)
    if m is None:
        return None
    return pl.read_parquet([str(lake.root / f) for f in m["files"]])


CRSP_DATASETS = ["dsf_v2", "stksecurityinfohist", "stkdistributions", "stkdelists", "dsp500list_v2", "dsp500"]


def pull_crsp_only(lake: Lake, start: date, end: date) -> dict[str, object]:
    """Step 1 of a live pull: CRSP from WRDS into the lake (needed to build the ISIN list for BMLL)."""
    from simp.data.crsp.wrds_loader import pull_crsp

    crsp = pull_crsp(start, end)
    write_raw(lake, crsp, "CRSP", {"start": str(start), "end": str(end)}, "wrds-ciz")
    out: dict[str, object] = {f"{s}/{d}": df.height for (s, d), df in crsp.items()}
    dsf = crsp.get(("crsp", "dsf_v2"))
    if dsf is not None and dsf.height and "dlycaldt" in dsf.columns:
        # WRDS publishes CRSP with a lag: the last date it had is the end of every later pull
        out["crsp_last_date"] = str(dsf["dlycaldt"].max())
    return out


def pull_live(lake: Lake, start: date, end: date, *, reuse_crsp: bool = False) -> str:
    """CRSP from WRDS (or the last CRSP pull with ``reuse_crsp``); BMLL from files staged by the
    isolated BMLL puller and registered with ``simp data register-bmll``."""
    from simp.data.lake.contracts import CONTRACTS

    if reuse_crsp:
        raw: dict[tuple[str, str], pl.DataFrame] = {}
        for ds in CRSP_DATASETS:
            df = _latest(lake, "crsp", ds)
            if df is None:
                raise DataMissingError(
                    f"no CRSP {ds} in the lake: run `simp data pull --source live --crsp-only` first"
                )
            raw[("crsp", ds)] = df
    else:
        pull_crsp_only(lake, start, end)
        raw = {("crsp", ds): df for ds in CRSP_DATASETS if (df := _latest(lake, "crsp", ds)) is not None}
    for ds in ("reference_listing", "daily_analytics", "classified_trades"):
        df = _latest(lake, "bmll", ds)
        if df is None:
            raise DataMissingError(
                f"BMLL {ds} not pulled: run the BMLL puller, then `simp data register-bmll`"
            )
        raw[("bmll", ds)] = df
    imb = _latest(lake, "bmll", "auction_imbalance")
    if imb is None:
        # Auction Imbalance detail is a Data Lab dataset; without it, imbalance falls back to zero
        # (flagged by the empty dataset) and daily AuctionOrderImbalance metrics still feed the TCA.
        c = CONTRACTS[("bmll", "auction_imbalance")]
        imb = pl.DataFrame(schema=dict(c.columns))
    raw[("bmll", "auction_imbalance")] = imb
    for ds in ("fill_behaviour", "book_30m"):  # fill-model inputs: optional (puller --fill)
        if (df := _latest(lake, "bmll", ds)) is not None:
            raw[("bmll", ds)] = df
    build_derived(lake, raw, "CRSP+BMLL", {"start": str(start), "end": str(end)})
    if ("bmll", "fill_behaviour") not in raw:
        log.info("fill.inputs_missing", hint="puller.py --fill, then simp data register-bmll")
    return lake.create_snapshot(
        [d for d in SNAPSHOT_DATASETS if d not in OPTIONAL_DATASETS]
        + [d for d in OPTIONAL_DATASETS if _in_this_pull(lake, d, raw)]
    )


def _in_this_pull(lake: Lake, d: tuple[str, str], raw: dict[tuple[str, str], pl.DataFrame]) -> bool:
    """Optional datasets join the snapshot when present; derived fill tables only when this pull's
    raw inputs had fill data (an older fill_daily must not be paired with new market data)."""
    if d == ("derived", "fill_daily"):
        return ("bmll", "fill_behaviour") in raw
    if d == ("derived", "book_30m"):
        return ("bmll", "book_30m") in raw
    return lake.latest_manifest(*d) is not None
