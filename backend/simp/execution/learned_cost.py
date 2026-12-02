"""A learned pre-trade cost model as T1's charged cost (``RunConfig.cost.model = "learned"``).

T1 charges a continuous order (TWAP/VWAP/POV/IS/high touch) one cost in bps against the mid, from SIMP's formula
(simp/execution/impact.py). With a learned model, that cost is the model's prediction for the trader order: its
expected cost from its start to the close against the arrival mid (spread plus walking the book;
docs/tca-regression.md). The model is pinned by sha256 when the run is submitted. A trader order the model
cannot price (no daily inputs, or a model reading the 30-minute history on a day before it) is charged the formula
instead and flagged ``COST_MODEL_FALLBACK``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from simp.data.market import MarketData
from simp.domain.records import TraderOrder

CONTINUOUS = ("HIGH_TOUCH", "ALGO_VWAP", "ALGO_TWAP", "ALGO_POV", "ALGO_IS")
FALLBACK_FLAG = "COST_MODEL_FALLBACK"


class LearnedCost:
    def __init__(self, sha: str, md: MarketData, snapshot: str, lake_root: Path | None = None) -> None:
        from simp.analytics import tca_models as tm
        from simp.data.lake.store import Lake
        from simp.data.stc_features import daily

        lake = Lake(lake_root) if lake_root else Lake()
        root = lake.root
        self.sha, self.md = sha, md
        self.model = tm.load(sha, root)
        self.name = self.model.name
        self.needs_history = tm.needs_history(self.model)
        d = daily(lake, snapshot)
        self._daily: dict[date, pl.DataFrame] = {
            k[0]: v for k, v in d.partition_by("date", as_dict=True).items()
        }
        self._hist: dict[date, pl.DataFrame] = {}
        if self.needs_history:
            h = tm.history_features(snapshot, root)
            if h is not None:
                h = h.select(
                    "permno",
                    "date",
                    pl.col("bucket").alias("start_bucket"),
                    *[c for c in tm._HIST_COLS if c in h.columns],
                )
                self._hist = {k[0]: v for k, v in h.partition_by("date", as_dict=True).items()}
        self.priced: set[str] = set()  # trader orders charged the learned cost
        self.fallback: set[str] = set()  # continuous trader orders charged the formula instead

    def predict_day(self, i: int, orders: Iterable[TraderOrder]) -> dict[str, float]:
        """Predicted cost (bps) of each continuous trader order of session ``i`` the model can price."""
        from simp.analytics.tca_models import _start_bucket
        from simp.data.stc_features import design_matrix

        md = self.md
        day = md.sessions[i]
        rows: list[dict[str, Any]] = []
        for o in orders:
            if str(o.strategy) not in CONTINUOUS:
                continue
            j = md.j(o.permno)
            rows.append(
                {
                    "trader_order_id": o.trader_order_id,
                    "permno": int(o.permno),
                    "date": day,
                    "start_bucket": _start_bucket(o.start_ts),
                    "qty": float(o.quantity),
                    "side": str(o.side),
                    "mic": str(md.primary[j]),
                }
            )
        if not rows:
            return {}
        x = pl.DataFrame(rows, schema_overrides={"start_bucket": pl.Int64})
        dly = self._daily.get(day)
        if dly is None:
            self.fallback.update(r["trader_order_id"] for r in rows)
            return {}
        x = x.join(dly.drop("date"), on="permno", how="left").with_columns(pl.lit(day).alias("date"))
        ok = (pl.col("adv30").is_not_null() & pl.col("spread_bps_lag1").is_not_null()).alias("_ok")
        if self.needs_history:
            h = self._hist.get(day)
            if h is None:
                self.fallback.update(r["trader_order_id"] for r in rows)
                return {}
            x = x.join(h.drop("date"), on=["permno", "start_bucket"], how="left")
            ok = (ok & pl.col("hist_stc_vol_bps").is_not_null()).alias("_ok")
        x = x.with_columns(ok)
        out: dict[str, float] = {}
        m = x["_ok"].to_numpy()
        if m.any():
            X = design_matrix(x.filter(pl.col("_ok"))).to_pandas()
            with np.errstate(all="ignore"):
                p = self.model.predict(X)
            for tid, v in zip(x.filter(pl.col("_ok"))["trader_order_id"].to_list(), p, strict=True):
                if np.isfinite(v):
                    out[tid] = float(max(v, 0.0))
        self.priced.update(out)
        self.fallback.update(r["trader_order_id"] for r in rows if r["trader_order_id"] not in out)
        return out
