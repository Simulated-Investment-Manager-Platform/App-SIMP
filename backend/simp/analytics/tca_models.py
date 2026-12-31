"""Learned pre-trade cost models for TCA (docs/tca-regression.md).

Each model predicts the expected cost, in bps of the arrival price, of an order worked from its start to the
close: the target of research/tca_model (``crossing_bps``; ``is_bps`` has the same expectation). The notebooks
train them on ``simp.data.stc_features.design_matrix`` and save one :class:`TcaModel` per file;
``simp data register-tca-models`` stores each in the lake under ``models/tca_cost/<sha256>.joblib`` with a JSON
card (name, kind, test scores). :func:`predict_orders` runs every registered model on a run's orders, so the TCA
panel can show what each predicted against the realised cost.

Formula models need no training data: ``simp_t1`` is SIMP's own T1 cost (``simp.execution.impact``) with the
default parameters, computed from the previous day's inputs so that it is a pre-trade estimate too.
"""

from __future__ import annotations

import hashlib
import json
import math
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import polars as pl
import structlog

from simp.errors import DataMissingError

log = structlog.get_logger(__name__)

KINDS = ("formula", "sklearn", "ensemble")


@dataclass
class TcaModel:
    """One cost model. ``predict`` takes ``design_matrix(...)`` as pandas and returns bps (NaN where an input
    is missing and the model cannot fill it)."""

    name: str
    kind: str
    features: list[str]
    estimator: Any = None  # sklearn estimator (kind "sklearn")
    formula: str | None = None  # kind "formula": a key of FORMULAS
    coef: list[float] | None = None  # fitted formula coefficients
    target: str = "bps"  # "bps" or "log": the estimator predicts log(cost)
    smear: float = 1.0  # log models: mean of exp(residual), back to the mean
    fill: dict[str, float] = field(default_factory=dict)  # imputation (training medians)
    scaler: Any = None  # sklearn scaler applied before the estimator
    members: list[TcaModel] = field(default_factory=list)  # kind "ensemble": averaged
    meta: dict[str, Any] = field(default_factory=dict)  # description, scores, training window

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        if self.kind == "ensemble":
            return np.nanmean(np.column_stack([m.predict(X) for m in self.members]), axis=1)
        if self.kind == "formula":
            return FORMULAS[str(self.formula)](X, self.coef)
        Z = X[self.features].astype(float)
        if self.fill:
            Z = Z.fillna(self.fill)
        A = Z.to_numpy()
        if self.scaler is not None:
            A = self.scaler.transform(A)
        p = np.asarray(self.estimator.predict(A if self.scaler is not None else Z), dtype=float)
        return np.exp(p) * self.smear if self.target == "log" else p


# ------------------------------------------------------------------ formula models
def _simp_t1(X: pd.DataFrame, coef: list[float] | None) -> np.ndarray:
    """SIMP's T1 continuous cost (simp.execution.impact.arrival_is_bps) with the run config's defaults:
    1/2 spread + Y sigma_d sqrt(Q/ADV20); here from the previous day's spread and intraday volatility."""
    from simp.config.run_config import CostModelParams

    y = CostModelParams().Y if not coef else coef[0]
    sig = X["vol_intraday_lag1_bps"].to_numpy(float) / 1e4
    q, adv = X["qty"].to_numpy(float), X["adv20_lit"].to_numpy(float)
    with np.errstate(invalid="ignore", divide="ignore"):
        imp = np.where((adv > 0) & (q > 0), y * sig * np.sqrt(q / adv) * 1e4, 0.0)
    return np.asarray(0.5 * X["spread_bps_lag1"].to_numpy(float) + imp, dtype=float)


def _sqrt_law(X: pd.DataFrame, coef: list[float] | None) -> np.ndarray:
    c, a, y = coef or [0.0, 1.0, 0.7]
    v = X["hist_stc_vol_bps"].to_numpy(float) * np.sqrt(X["pct_adv30"].to_numpy(float))
    return np.asarray(c + a * X["half_spread"].to_numpy(float) + y * v, dtype=float)


def _spread_participation(X: pd.DataFrame, coef: list[float] | None) -> np.ndarray:
    b = coef or [0.0] * 6
    p, hs = X["participation_stc"].to_numpy(float), X["half_spread"].to_numpy(float)
    v = X["hist_stc_vol_bps"].to_numpy(float)
    return np.asarray(
        b[0] + b[1] * hs + b[2] * hs * np.sqrt(p) + b[3] * hs * p + b[4] * hs * p**2 + b[5] * v * np.sqrt(p),
        dtype=float,
    )


FORMULAS: dict[str, Callable[[pd.DataFrame, list[float] | None], np.ndarray]] = {
    "simp_t1": _simp_t1,
    "sqrt_law": _sqrt_law,
    "spread_participation": _spread_participation,
}


# ------------------------------------------------------------------ registry in the lake
def _root(lake_root: Path) -> Path:
    return lake_root / "models" / "tca_cost"


def register(path: Path, lake_root: Path) -> list[str]:
    """Register every ``*.joblib`` model in ``path`` (a file or a folder); returns their hashes."""
    import joblib

    files = sorted(path.glob("*.joblib")) if path.is_dir() else [path]
    if not files:
        raise DataMissingError(f"no *.joblib model in {path}")
    d = _root(lake_root)
    d.mkdir(parents=True, exist_ok=True)
    out = []
    builtin = {c["name"] for c, _ in builtin_models()}
    for f in files:
        raw = f.read_bytes()
        m = joblib.load(f)
        if not isinstance(m, TcaModel):
            raise DataMissingError(f"{f.name} is not a TcaModel (made by research/tca_model notebook 03?)")
        sha = hashlib.sha256(raw).hexdigest()
        (d / f"{sha}.joblib").write_bytes(raw)
        card = {
            "sha256": sha,
            "name": m.name,
            "kind": m.kind,
            "features": m.features,
            "registered_at": datetime.now(UTC).isoformat(),
            "source": str(f),
            **{
                k: v
                for k, v in m.meta.items()
                if k
                in (
                    "description",
                    "scores",
                    "trained_on",
                    "monotone_in_size",
                    "role",
                    "quantile",
                    "fit_seconds",
                    "inputs",
                )
            },
            # SIMP computes its own formulas: a card under a built-in name only carries their test scores
            "builtin": m.name in builtin,
        }
        (d / f"{sha}.json").write_text(json.dumps(card, indent=1, default=str))
        out.append(sha)
    return out


def registered(lake_root: Path) -> list[dict[str, Any]]:
    """Cards of every registered model, oldest first."""
    d = _root(lake_root)
    cards = [json.loads(p.read_text()) for p in d.glob("*.json")] if d.exists() else []
    return sorted(cards, key=lambda c: c["registered_at"])


def latest_by_name(lake_root: Path) -> list[dict[str, Any]]:
    """The newest registration of each model name."""
    by: dict[str, dict[str, Any]] = {}
    for c in registered(lake_root):
        by[c["name"]] = c
    return list(by.values())


def load(sha: str, lake_root: Path) -> TcaModel:
    import joblib

    p = _root(lake_root) / f"{sha}.joblib"
    if not p.exists():
        raise DataMissingError(f"TCA model {sha[:12]} is not registered in this lake")
    if hashlib.sha256(p.read_bytes()).hexdigest() != sha:
        raise DataMissingError(f"TCA model {sha[:12]} does not match its hash (file changed)")
    m = joblib.load(p)
    assert isinstance(m, TcaModel)
    return m


def builtin_models() -> list[tuple[dict[str, Any], TcaModel]]:
    """Models every lake has without registering anything: SIMP's own T1 cost."""
    m = TcaModel(
        "simp_t1",
        "formula",
        ["spread_bps_lag1", "vol_intraday_lag1_bps", "qty", "adv20_lit"],
        formula="simp_t1",
        meta={"description": "SIMP's T1 cost: 1/2 spread + 0.7 sigma_d sqrt(Q/ADV20), previous day's inputs"},
    )
    return [({"sha256": "builtin:simp_t1", "name": "simp_t1", "kind": "formula", **m.meta}, m)]


def model_cards(lake_root: Path) -> list[dict[str, Any]]:
    """Cards of the models the TCA panel uses: built-in formulas (with the scores the notebook measured for
    them, when registered) and the newest registration of every other name."""
    out = [c for c, _ in builtin_models()]
    builtin = {c["name"]: c for c in out}
    for card in latest_by_name(lake_root):
        if card["name"] in builtin:
            builtin[card["name"]].update({k: card[k] for k in ("scores", "monotone_in_size") if k in card})
        else:
            out.append(card)
    return out


def finite(x: float) -> float | None:
    return float(x) if x is not None and math.isfinite(x) else None


# ------------------------------------------------------------------ a run's orders through every model
CONTINUOUS = {"HIGH_TOUCH", "ALGO_VWAP", "ALGO_TWAP", "ALGO_POV", "ALGO_IS"}
_FEATURES: dict[str, Any] = {}  # snapshot -> stc_features.features (seconds to build; kept per process)
_MODELS: dict[str, TcaModel] = {}  # sha -> loaded model
SKIPPED: dict[str, str] = {}  # model name -> why it could not be loaded here


def available_models(lake_root: Path) -> list[tuple[dict[str, Any], TcaModel]]:
    """Built-in formulas, then the newest registration of each name."""
    out = builtin_models()
    builtin = {c["name"]: c for c, _ in out}
    for card in model_cards(lake_root):
        if card["name"] in builtin:  # keep SIMP's own formula, with the scores the notebook measured for it
            builtin[card["name"]].update({k: card[k] for k in ("scores", "monotone_in_size") if k in card})
            continue
        sha = card["sha256"]
        if sha not in _MODELS:
            try:
                _MODELS[sha] = load(sha, lake_root)
            except Exception as e:  # noqa: BLE001 - e.g. LightGBM without libomp: skip it, keep the rest
                SKIPPED[card["name"]] = f"{type(e).__name__}: {str(e)[:200]}"
                continue
        out.append((card, _MODELS[sha]))
    return out


def _start_bucket(ts: Any) -> int | None:
    if ts is None:
        return None
    t = pd.Timestamp(ts)
    t = (t.tz_localize("UTC") if t.tzinfo is None else t).tz_convert("America/New_York")
    m = (t.hour * 60 + t.minute) - (9 * 60 + 30)
    return int(min(max(m // 30, 0), 12))


def run_orders(run_id: str) -> pl.DataFrame:
    """A run's parent orders with what the models need: the main trader order's start and strategy, and the
    realised cost against arrival (``execution_bps``, fees excluded: the models' target)."""
    from sqlalchemy import text

    from simp.db.session import get_engine

    q = text(
        """
        select t.pm_order_id, t.date, t.permno, t.ticker, t.side, t.quantity, t.filled_qty, t.exec_notional,
               t.notional, t.main_strategy, t.size_bucket, t.pct_adv, t.execution_bps, t.exec_cost_bps,
               t.avg_price, t.vwap_interval, t.arrival_price,
               (select o.start_ts from trader_order o where o.pm_order_id = t.pm_order_id
                 order by o.quantity desc limit 1) as start_ts
        from tca_order t where t.run_id = :r
        """
    )
    with get_engine().connect() as c:
        rows = [dict(r) for r in c.execute(q, {"r": run_id}).mappings().all()]
    if not rows:
        return pl.DataFrame()
    for r in rows:
        r["start_bucket"] = _start_bucket(r.pop("start_ts"))
        for k in (
            "quantity",
            "filled_qty",
            "exec_notional",
            "notional",
            "avg_price",
            "vwap_interval",
            "arrival_price",
        ):
            r[k] = float(r[k]) if r[k] is not None else None
        # against the market's VWAP over the order's own interval: the price move during the day mostly cancels
        px, vw = r.pop("avg_price"), r.pop("vwap_interval")
        s = 1.0 if r["side"] == "BUY" else -1.0
        r["vwap_cost_bps"] = s * (px - vw) / vw * 1e4 if px and vw else None
    return pl.DataFrame(rows, infer_schema_length=None)


def needs_history(m: TcaModel) -> bool:
    """Whether the model reads the 30-minute start-to-close history (so it has no estimate before
    2026-03-16); models on daily inputs alone price orders on any date."""
    from simp.data.stc_features import HISTORY_INPUTS

    if m.kind == "ensemble":
        return any(needs_history(x) for x in m.members)
    if m.kind == "formula":
        return m.formula in ("sqrt_law", "spread_participation")
    return bool(set(m.features) & HISTORY_INPUTS)


_DAILY: dict[str, Any] = {}  # snapshot -> stc_features.daily
_HIST_COLS = [
    "hist_stc_vol_bps",
    "hist_stc_vol_pk_bps",
    "hist_stc_spread_bps",
    "hist_stc_volume_frac",
    "hist_stc_depth_shares",
    "hist_stc_cancel_ratio",
    "hist_stc_volume",
]


def history_features(snapshot: str, lake_root: Path) -> pl.DataFrame | None:
    """The 30-minute start-to-close features of a snapshot, or None when it has no usable 30-minute data
    (pulled before the bucket-stamp fix, or without midpoints). Kept per process."""
    from simp.data.lake.store import Lake
    from simp.data.stc_features import features

    if snapshot not in _FEATURES:
        try:
            _FEATURES[snapshot] = features(Lake(lake_root) if lake_root != Lake().root else Lake(), snapshot)
        except LookupError as e:
            _FEATURES[snapshot] = str(e)
    f = _FEATURES[snapshot]
    return f if isinstance(f, pl.DataFrame) else None


def history_note(snapshot: str) -> str | None:
    f = _FEATURES.get(snapshot)
    return f if isinstance(f, str) else None


def _read_cache(path: Path) -> pl.DataFrame | None:
    """The cached predictions, or None when there are none or the file cannot be read (it is rebuilt)."""
    if not path.exists():
        return None
    try:
        return pl.read_parquet(path)
    except pl.exceptions.PolarsError:
        log.warning("prediction cache unreadable, rebuilding", file=path.name)
        return None


def _write_cache(path: Path, df: pl.DataFrame) -> None:
    """Write next to the target, then rename: a reader or a second writer never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        df.write_parquet(tmp)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def predict_run(run_id: str, snapshot: str, lake_root: Path) -> tuple[pl.DataFrame, list[dict[str, Any]]]:
    """Every model's predicted cost (bps) for each continuous order of a run, cached in the lake per run and
    model set. A model on daily inputs prices every continuous order; one that reads the 30-minute history
    only the orders that have it (from 2026-03-16). Returns (one row per order with a column per model, the
    model cards, each with ``needs_history``)."""
    from simp.data.lake.store import Lake
    from simp.data.stc_features import daily, design_matrix

    models = available_models(lake_root)
    for c, m in models:
        c["needs_history"] = needs_history(m)
    cards = [c for c, _ in models]
    shas = "v3|" + "|".join(sorted(str(c["sha256"]) for c in cards))  # v3: daily-input models
    key = hashlib.md5((shas + snapshot).encode()).hexdigest()[:12]
    cache = lake_root / "cache" / "tca_model_pred" / f"{run_id}__{key}.parquet"
    cached = _read_cache(cache)
    if cached is not None:
        return cached, cards
    o = run_orders(run_id)
    if o.height == 0:
        return o, cards
    lake = Lake(lake_root) if lake_root != Lake().root else Lake()
    if snapshot not in _DAILY:
        _DAILY[snapshot] = daily(lake, snapshot)
    want = o.select(pl.struct("permno", "date")).to_series().implode()
    dly = _DAILY[snapshot].filter(pl.struct("permno", "date").is_in(want))
    hist = history_features(snapshot, lake_root)
    if hist is not None:
        hist = hist.filter(pl.struct("permno", "date").is_in(want)).select(
            "permno",
            "date",
            pl.col("bucket").alias("start_bucket"),
            *[c for c in _HIST_COLS if c in hist.columns],
        )
    smap = lake.read(snapshot, "derived", "security_map").select("permno", "opol", "valid_from", "valid_to")
    mic = (
        o.select("pm_order_id", "permno", "date")
        .join(smap, on="permno", how="left")
        .filter((pl.col("valid_from") <= pl.col("date")) & (pl.col("date") <= pl.col("valid_to")))
        .unique("pm_order_id", keep="first")
        .select("pm_order_id", pl.col("opol").alias("mic"))
    )
    x = (
        o.join(mic, on="pm_order_id", how="left")
        .with_columns(pl.col("quantity").alias("qty"))
        .join(dly, on=["permno", "date"], how="left")
    )
    if hist is not None:
        x = x.join(hist, on=["permno", "date", "start_bucket"], how="left")
    applicable = pl.col("main_strategy").is_in(list(CONTINUOUS)) & pl.col("start_bucket").is_not_null()
    has_daily = pl.col("adv30").is_not_null() & pl.col("spread_bps_lag1").is_not_null()
    has_hist = pl.col("hist_stc_vol_bps").is_not_null() if "hist_stc_vol_bps" in x.columns else pl.lit(False)
    x = x.with_columns(
        applicable.alias("applicable"),
        has_daily.alias("has_daily"),
        (has_daily & has_hist).alias("has_history"),
    )
    X = design_matrix(x).to_pandas()
    out = x.select(
        "pm_order_id",
        "date",
        "ticker",
        "side",
        "quantity",
        "exec_notional",
        "notional",
        "main_strategy",
        "size_bucket",
        "pct_adv",
        "start_bucket",
        "arrival_price",
        "execution_bps",
        "vwap_cost_bps",
        "applicable",
        "has_daily",
        "has_history",
    )
    app = out["applicable"].to_numpy()
    rows = {False: app & out["has_daily"].to_numpy(), True: app & out["has_history"].to_numpy()}
    for card, m in models:
        ok = rows[bool(card["needs_history"])]
        p = np.full(out.height, np.nan)
        if ok.any():
            with np.errstate(all="ignore"):
                p[ok] = m.predict(X.loc[ok])
        out = out.with_columns(pl.Series(f"pred__{card['name']}", p))
    _write_cache(cache, out)
    return out, cards


ACTUALS = {
    "vwap": (
        "vwap_cost_bps",
        "average fill against the market VWAP over the order's interval (the day's price move mostly removed)",
    ),
    "arrival": (
        "execution_bps",
        "average fill against the arrival price, fees excluded (includes the price move while working)",
    ),
}


def compare(
    preds: pl.DataFrame, cards: list[dict[str, Any]], top: int = 300, actual: str = "vwap"
) -> dict[str, Any]:
    """Each model's prediction against the realised cost over a run's orders (weighted by executed $).
    ``actual``: "vwap" (against the interval VWAP: the timing noise mostly cancels, so per-order closeness
    means something) or "arrival" (the models' own definition, but each order also carries its price move)."""
    col, what = ACTUALS[actual]
    for name_, _ in ACTUALS.values():
        if name_ not in preds.columns:
            preds = preds.with_columns(pl.lit(None, dtype=pl.Float64).alias(name_))
    preds = preds.with_columns(pl.col(col).alias("_actual"))
    est = [c for c in cards if c.get("role", "estimate") == "estimate"]
    rng_ = {c["name"]: c for c in cards if c.get("role") == "range"}
    names = [c["name"] for c in est]
    if "has_daily" not in preds.columns:  # a table from before the daily-input models
        preds = preds.with_columns(
            pl.col("has_features").alias("has_daily"), pl.col("has_features").alias("has_history")
        )
    d = preds.filter(
        pl.col("applicable")
        & pl.col("has_daily")
        & pl.col("_actual").is_finite()
        & (pl.col("exec_notional") > 0)
    )
    app = preds["applicable"] if preds.height else pl.Series([], dtype=pl.Boolean)
    base = {
        "orders": preds.height,
        "compared": d.height,
        "not_continuous": int((~app).sum()) if preds.height else 0,
        "no_inputs": int((app & ~preds["has_daily"]).sum()) if preds.height else 0,
        # continuous orders before the 30-minute history: only the models on daily inputs price them
        "daily_only": int((app & preds["has_daily"] & ~preds["has_history"]).sum()) if preds.height else 0,
    }
    if d.height == 0:
        return {**base, "models": [], "by_size": [], "orders_detail": []}
    w = d["exec_notional"].cast(pl.Float64).to_numpy()
    y = d["_actual"].cast(pl.Float64).to_numpy()
    P = np.column_stack([d[f"pred__{n}"].cast(pl.Float64).to_numpy() for n in names])
    err = np.abs(P - y[:, None])
    closest = np.nanargmin(np.where(np.isfinite(err), err, np.inf), axis=1)
    ya = float(np.average(y, weights=w))
    models = []
    for k, c in enumerate(est):
        p = P[:, k]
        f = np.isfinite(p)
        pa = float(np.average(p[f], weights=w[f])) if f.any() else float("nan")
        yk = float(np.average(y[f], weights=w[f])) if f.any() else float("nan")  # on this model's own orders
        models.append(
            {
                "name": c["name"],
                "kind": c.get("kind"),
                "description": c.get("description"),
                "sha256": c["sha256"],
                "test_scores": c.get("scores"),
                "monotone_in_size": c.get("monotone_in_size"),
                "needs_history": c.get("needs_history"),
                "predicted_bps": finite(pa),
                "actual_bps": finite(yk),
                "bias_bps": finite(pa - yk),
                "mae_bps": finite(float(np.average(err[f, k], weights=w[f]))) if f.any() else None,
                "closest_share": float((closest == k).mean()),
                "corr": finite(float(np.corrcoef(p[f], y[f])[0, 1])) if f.sum() > 2 else None,
                "coverage": float(f.mean()),
            }
        )
    # closest overall: only among models that priced (nearly) all compared orders, so none wins by skipping
    ranked = sorted(
        (m for m in models if m["mae_bps"] is not None and m["coverage"] >= 0.9), key=lambda m: m["mae_bps"]
    )
    by_size = []
    for b, g in d.group_by("size_bucket", maintain_order=True):
        gw = g["exec_notional"].cast(pl.Float64).to_numpy()
        row: dict[str, Any] = {
            "size_bucket": b[0],
            "orders": g.height,
            "actual_bps": finite(float(np.average(g["_actual"].cast(pl.Float64).to_numpy(), weights=gw))),
        }
        for n in names:
            v = g[f"pred__{n}"].cast(pl.Float64).to_numpy()
            f = np.isfinite(v)
            row[n] = finite(float(np.average(v[f], weights=gw[f]))) if f.any() else None
        by_size.append(row)
    detail = d.with_columns(pl.Series("closest", [names[i] for i in closest])).sort(
        "exec_notional", descending=True
    )
    keep = [
        "pm_order_id",
        "date",
        "ticker",
        "side",
        "exec_notional",
        "pct_adv",
        "main_strategy",
        "start_bucket",
        "execution_bps",
        "vwap_cost_bps",
        "closest",
    ] + [f"pred__{n}" for n in names]
    keep += [f"pred__{n}" for n in ("hgb_q10", "hgb_q90") if n in rng_]
    return {
        **base,
        "actual": actual,
        "actual_definition": what,
        "best": ranked[0]["name"] if ranked else None,
        "actual_bps": finite(ya),
        "models": models,
        "by_size": by_size,
        "orders_detail": detail.head(top).select(keep).with_columns(pl.col("date").cast(pl.Utf8)).to_dicts(),
    }
