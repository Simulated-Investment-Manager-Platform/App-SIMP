"""TCA aggregates, heatmap, scatter, method comparison, outliers and the one-date study."""

from __future__ import annotations

import math
from datetime import date, time
from typing import Any

import numpy as np
import polars as pl
from fastapi import APIRouter, Depends, HTTPException, Query

from simp.analytics import aggregate as A
from simp.api.deps import User, current_user, one, rows
from simp.db.session import clean_json, get_engine

router = APIRouter(tags=["tca"])


def _frames(run_id: str, on: date | None, reason: str | None) -> tuple[pl.DataFrame, pl.DataFrame]:
    w = "run_id=:r"
    p: dict[str, Any] = {"r": run_id}
    if on:
        w += " and date=:d"
        p["d"] = on
    reasons = [x for x in (reason or "").split(",") if x]
    with get_engine().connect() as c:
        from sqlalchemy import text

        t = c.execute(text(f"select * from tca_order where {w}"), p).mappings().all()  # noqa: S608
        r = c.execute(text(f"select * from reprice where {w}"), p).mappings().all()  # noqa: S608
    tca = pl.DataFrame([dict(x) for x in t], infer_schema_length=None) if t else pl.DataFrame()
    rep = (
        pl.DataFrame([dict(x) for x in r], infer_schema_length=None)
        if r
        else pl.DataFrame({"pm_order_id": []})
    )
    if tca.height:
        num = [c for c, d in tca.schema.items() if str(d).startswith("Decimal")]
        tca = tca.with_columns([pl.col(c).cast(pl.Float64) for c in num])
        if reasons:
            tca = tca.filter(pl.col("reason").is_in(reasons))
    if rep.height:
        num = [c for c, d in rep.schema.items() if str(d).startswith("Decimal")]
        rep = rep.with_columns([pl.col(c).cast(pl.Float64) for c in num])
    return tca, rep


def _td(run_id: str) -> dict[str, Any] | None:
    r = one("select summary from run where run_id=:r", r=run_id)
    f = ((r or {}).get("summary") or {}).get("fund") or {}
    if not f.get("available"):
        return None
    return {
        "td_net_bps": f["td_net_bps"],
        "td_gross_bps": f["td_gross_bps"],
        "te_bps": f["te_bps"],
        "benchmark": f["benchmark_label"],
    }


@router.get("/runs/{run_id}/tca")
def tca(
    run_id: str,
    group_by: str = "size_bucket",
    method: str = "ACTUAL",
    metric: str = "exec",
    on: date | None = Query(None, alias="date"),
    reason: str | None = None,
    _: User = Depends(current_user),
) -> dict[str, Any]:
    if method not in A.METHODS:
        raise HTTPException(422, f"method must be one of {A.METHODS}")
    t, r = _frames(run_id, on, reason)
    label = (one("select data_label from run where run_id=:r", r=run_id) or {}).get("data_label")
    if t.height == 0:
        return {
            "method": method,
            "metric": metric,
            "weighting": "notional",
            "groups": [],
            "total": None,
            "fallbacks": {},
            "td": _td(run_id),
            "data_label": label,
            "empty": "no TCA rows for this selection",
        }
    df = A.cost_frame(t, r, method, metric)
    by = [g for g in group_by.split(",") if g]
    return clean_json(
        {
            "method": method,
            "metric": metric,
            "weighting": "notional",
            "groups": A.group(df, by),
            "total": {"key": {}, **A.summarise(df)},
            "fallbacks": A.fallback_report(t),
            "td": _td(run_id),
            "data_label": label,
        }
    )


@router.get("/runs/{run_id}/tca/heatmap")
def heatmap(
    run_id: str,
    method: str = "ACTUAL",
    metric: str = "exec",
    on: date | None = Query(None, alias="date"),
    reason: str | None = None,
    _: User = Depends(current_user),
) -> dict[str, Any]:
    t, r = _frames(run_id, on, reason)
    if t.height == 0:
        return {"x": [], "y": [], "cells": []}
    return clean_json({**A.heatmap(A.cost_frame(t, r, method, metric)), "weighting": "notional"})


@router.get("/runs/{run_id}/tca/scatter")
def scatter(
    run_id: str,
    method: str = "ACTUAL",
    metric: str = "exec",
    x: str = "pct_auction",
    on: date | None = Query(None, alias="date"),
    reason: str | None = None,
    _: User = Depends(current_user),
) -> list[dict[str, Any]]:
    t, r = _frames(run_id, on, reason)
    if t.height == 0:
        return []
    return clean_json(
        A.scatter(
            A.cost_frame(t, r, method, metric),
            x if x in ("pct_auction", "pct_adv", "pct_exp_auction") else "pct_auction",
        )
    )


@router.get("/runs/{run_id}/tca/methods")
def methods(
    run_id: str,
    metric: str = "vs_close",
    on: date | None = Query(None, alias="date"),
    reason: str | None = None,
    _: User = Depends(current_user),
) -> dict[str, Any]:
    t, r = _frames(run_id, on, reason)
    if t.height == 0:
        return {"methods": []}
    return clean_json({"metric": metric, "methods": A.method_comparison(t, r, metric)})


@router.get("/runs/{run_id}/tca/outliers")
def outliers(
    run_id: str, on: date | None = Query(None, alias="date"), n: int = 20, _: User = Depends(current_user)
) -> list[dict[str, Any]]:
    t, r = _frames(run_id, on, None)
    if t.height == 0 or r.height == 0:
        return []
    return clean_json(A.outliers(t, r, n))


@router.get("/runs/{run_id}/tca/dates")
def tca_dates(run_id: str, _: User = Depends(current_user)) -> list[dict[str, Any]]:
    return rows(
        "select date, count(*) orders, sum(exec_notional) notional, "
        "sum(case when reason in ('INDEX_REBALANCE','INDEX_ADD','INDEX_DELETE') then 1 else 0 end) rebalance_orders "
        "from tca_order where run_id=:r group by date order by date",
        r=run_id,
    )


@router.get("/runs/{run_id}/tca/concentration")
def concentration(run_id: str, _: User = Depends(current_user)) -> list[dict[str, Any]]:
    r = one("select summary from run where run_id=:r", r=run_id)
    return list(((r or {}).get("summary") or {}).get("concentration") or [])


@router.get("/runs/{run_id}/tca/fill")
def fill_probability(run_id: str, _: User = Depends(current_user)) -> dict[str, Any]:
    """Probability-of-fill TCA: passive postings, fill rate realised vs predicted (calibration
    table), breakdowns by venue / strategy / broker / level / time of day / size, and the cost of
    non-fills. From the run summary; runs from before fill models report ``available: false``."""
    r = one("select summary, config, data_label from run where run_id=:r", r=run_id)
    if r is None:
        raise HTTPException(404, f"run {run_id} not found")
    f = (r.get("summary") or {}).get("fill")
    if f is None:
        model = ((r.get("config") or {}).get("fill") or {}).get("model", "always")
        f = {"available": False, "model": model, "reason": "this run has no fill-model results"}
    return clean_json({**f, "data_label": r.get("data_label")})


@router.get("/fill/models")
def fill_models(_: User = Depends(current_user)) -> dict[str, Any]:
    """Lab-trained fill surfaces registered in this lake (latest last, with their model card's ship test and
    validation) and the latest simulator validation (research/fill_model notebooks 03 and 04)."""
    from simp.data.fill_surface import latest_validation, registered
    from simp.data.lake.store import Lake

    root = Lake().root
    surfaces = []
    for m in registered(root):
        card = m.get("model_card") or {}
        surfaces.append(
            {
                "sha256": m["sha256"],
                "registered_at": m["registered_at"],
                "rows": m["rows"],
                "inputs": m["inputs"],
                "name": card.get("name"),
                "ship_test": card.get("ship_test"),
                "data": card.get("data"),
                "validation": card.get("validation"),
            }
        )
    return clean_json({"surfaces": surfaces, "validation": latest_validation(root)})


@router.get("/runs/{run_id}/netting")
def netting(run_id: str, _: User = Depends(current_user)) -> dict[str, Any]:
    r = one("select summary from run where run_id=:r", r=run_id)
    ev = rows(
        "select date, sum(saved_notional) saved, sum(crossed_shares) shares, count(*) names from netting where run_id=:r "
        "group by date order by date",
        r=run_id,
    )
    return {"summary": ((r or {}).get("summary") or {}).get("netting"), "by_date": ev}


@router.get("/runs/{run_id}/study/one-date")
def one_date(
    run_id: str, on: date = Query(date(2026, 3, 20), alias="date"), _: User = Depends(current_user)
) -> dict[str, Any]:
    """Phase 3 deliverable: one row per PM order on one rebalance date — BMLL market figures, size
    against liquidity, three repricings, the handoff T0 fill, weighted totals, scatter, the
    orders where methods disagree most, and a T2 tick replay of the top ten by notional."""
    from simp.api.routers.market import market_data

    t, r = _frames(run_id, on, None)
    if t.height == 0:
        dates = rows(
            "select distinct date from tca_order where run_id=:r and reason='INDEX_REBALANCE' order by date",
            r=run_id,
        )
        raise HTTPException(
            404,
            {
                "message": f"no orders executed on {on} in this run",
                "rebalance_dates": [str(d["date"]) for d in dates],
            },
        )
    md = market_data()
    j = t.join(r, on="pm_order_id", how="left", suffix="_r")
    pms = {
        x["pm_order_id"]: x
        for x in rows(
            "select pm_order_id, decision_ts, quantity_adjustment_factor from pm_order where run_id=:r and exec_date=:d",
            r=run_id,
            d=on,
        )
    }
    out = []
    i = md.cal.index(on) if md is not None and md.cal.is_session(on) else None
    for x in j.sort("exec_notional", descending=True).iter_rows(named=True):
        row: dict[str, Any] = {
            k: x.get(k)
            for k in (
                "pm_order_id",
                "ticker",
                "permno",
                "side",
                "quantity",
                "notional",
                "reason",
                "decision_price",
                "exec_notional",
                "pct_adv",
                "pct_auction",
                "pct_exp_auction",
                "spread_bps",
                "vol_intraday",
                "imbalance_side",
                "imbalance_notional",
                "vwap_day",
                "close_price",
                "is_bps",
                "exec_cost_bps",
                "main_strategy",
                "t0_bps",
                "moc_price",
                "moc_bps",
                "moc_vs_close_bps",
                "vwap_price",
                "vwap_bps",
                "arrival_price_r",
                "arrival_bps",
                "handoff_price",
                "handoff_bps",
            )
        }
        row["decision_ts"] = pms.get(x["pm_order_id"], {}).get("decision_ts")
        if md is not None and i is not None and x["permno"] in md.pos:
            jj = md.j(x["permno"])
            row.update(
                auction_price=float(md.auc_price[i, jj]),
                auction_volume=float(md.auc_vol[i, jj]),
                auction_notional=float(md.auc_vol[i, jj] * md.prc[i, jj]),
                imbalance_qty=float(md.imbalance[i, jj]),
                adv20=float(md.adv20[i, jj]),
                adv60=float(md.adv60[i, jj]),
            )
        out.append(row)
    totals = []
    for m in ("T0", "MOC", "VWAP", "ARRIVAL", "HANDOFF", "ACTUAL"):
        df = A.cost_frame(t, r, m, "is" if m == "ACTUAL" else "vs_decision")
        s = A.summarise(df, n_boot=500)
        df2 = A.cost_frame(t, r, m, "exec" if m == "ACTUAL" else "vs_close")
        s2 = A.summarise(df2, n_boot=500)
        totals.append(
            {
                "method": m,
                "vs_decision_bps": s["cost_bps"],
                "vs_decision_usd": s["cost_usd"],
                "vs_close_bps": s2["cost_bps"],
                "vs_close_usd": s2["cost_usd"],
                "ci90_vs_close": s2["ci90"],
                "notional": s["notional"],
            }
        )
    t2 = _t2_top10(run_id, on, out[:10]) if md is not None and i is not None else []
    largest_rebal = max(
        (o for o in out if o["reason"] == "INDEX_REBALANCE"),
        key=lambda o: o["exec_notional"] or 0,
        default=None,
    )
    largest_initial = one(
        "select t.pm_order_id, t.ticker, t.exec_notional, t.date, t.exec_cost_bps, t.is_bps from tca_order t "
        "where run_id=:r and reason='INITIAL' order by exec_notional desc limit 1",
        r=run_id,
    )
    largest_any = one(
        "select t.pm_order_id, t.ticker, t.exec_notional, t.date, t.exec_cost_bps from tca_order t where run_id=:r "
        "and reason in ('INDEX_REBALANCE','INDEX_ADD','INDEX_DELETE') order by exec_notional desc limit 1",
        r=run_id,
    )
    return clean_json(
        {
            "date": str(on),
            "orders": out,
            "totals": totals,
            "weighting": "notional",
            "scatter": A.scatter(A.cost_frame(t, r, "MOC", "vs_close"), "pct_auction", 2000),
            "disagreement": A.outliers(t, r, 15),
            "t2_top10": t2,
            "callouts": {
                "largest_rebalance_order_on_date": largest_rebal,
                "largest_rebalance_order_in_run": largest_any,
                "largest_initial_order": largest_initial,
            },
            "fallbacks": A.fallback_report(t),
        }
    )


def _t2_top10(run_id: str, on: date, top: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reprice the top-ten orders by notional with the T2 tick-replay model (VWAP 09:30-15:50,
    10% interval cap), without touching the stored run."""
    from simp.accounting.calendar import ny_ts
    from simp.api.routers.market import market_data
    from simp.config.run_config import CostModelParams
    from simp.domain.enums import ExecutionModel, side_sign
    from simp.domain.ids import IdFactory
    from simp.domain.records import TraderOrder
    from simp.errors import ExecutionModelUnavailable
    from simp.execution.intraday import IntradayService
    from simp.execution.models import Executor

    md = market_data()
    assert md is not None  # noqa: S101 - caller checked
    intra = IntradayService(md)
    try:
        ex = Executor(md, intra, ExecutionModel.T2, CostModelParams(), IdFactory("t2-" + run_id), run_id, 1)
    except ExecutionModelUnavailable as e:
        return [{"error": str(e)}]
    i = md.cal.index(on)
    out = []
    for o in top:
        if o.get("permno") not in md.pos:
            continue
        f = 1.0
        q = float(o["quantity"])
        to = TraderOrder(
            "T2",
            o["pm_order_id"],
            run_id,
            "DESK",
            "ALGO_VWAP",
            None,
            "BRK_A",
            q * f,
            ny_ts(on, time(9, 30)),
            ny_ts(on, time(15, 50)),
            0.0,
            {},
            "NEW",
            1.5,
            permno=int(o["permno"]),
            side=str(o["side"]),
        )
        res = ex.execute(i, [to])
        qx = sum(x.quantity for x in res.fills)
        px = sum(x.quantity * x.price for x in res.fills) / qx if qx else float("nan")
        s = side_sign(str(o["side"]))
        pd_ = float(o["decision_price"])
        close = float(md.prc[i, md.j(int(o["permno"]))])
        out.append(
            {
                "pm_order_id": o["pm_order_id"],
                "ticker": o["ticker"],
                "notional": o["exec_notional"],
                "t2_avg_price": px,
                "t2_fill_rate": qx / q if q else None,
                "t2_vs_decision_bps": s * (px - pd_) / pd_ * 1e4 if qx else None,
                "t2_vs_close_bps": s * (px - close) / close * 1e4 if qx else None,
                "moc_vs_close_bps": o.get("moc_vs_close_bps"),
                "fills": len(res.fills),
                "pct_adv": o.get("pct_adv"),
            }
        )
    return out


def _finite(x: Any) -> bool:
    return isinstance(x, int | float) and math.isfinite(x)


__all__ = ["router", "np"]


@router.get("/tca/cost-models")
def cost_models(_: User = Depends(current_user)) -> dict[str, Any]:
    """Pre-trade cost models available to the TCA panel: SIMP's T1 formula and the newest registration of each
    model trained by research/tca_model notebook 03, with their test scores."""
    from simp.analytics.tca_models import model_cards
    from simp.data.lake.store import Lake

    return clean_json({"models": model_cards(Lake().root)})


@router.get("/runs/{run_id}/tca/cost-models")
def run_cost_models(
    run_id: str, top: int = 300, actual: str = "vwap", _: User = Depends(current_user)
) -> dict[str, Any]:
    """What each cost model predicted for this run's continuous orders against what they cost, weighted by
    executed $; which model came closest. Models on daily inputs price orders on any date; the ones reading
    the 30-minute start-to-close history only orders from 2026-03-16."""
    from simp.analytics.tca_models import ACTUALS, SKIPPED, compare, predict_run

    if actual not in ACTUALS:
        raise HTTPException(422, f"actual must be one of {list(ACTUALS)}")
    r = one("select data_snapshot_hashes, config from run where run_id=:r", r=run_id)
    if not r:
        raise HTTPException(404, "run not found")
    snap, note = _features_snapshot(r)
    if not snap:
        return {"available": False, "reason": "this run has no lake snapshot"}
    from simp.data.lake.store import Lake

    preds, cards = predict_run(run_id, snap, Lake().root)
    cfg = r.get("config") or {}
    return clean_json(
        {
            "available": True,
            "execution_model": cfg.get("execution_model"),
            # a run that charged a learned model: its realised costs partly come from that model
            "charged_cost_model": (cfg.get("cost") or {}).get("learned")
            if (cfg.get("cost") or {}).get("model") == "learned"
            else None,
            "snapshot": snap[:12],
            "snapshot_note": note,
            "skipped_models": dict(SKIPPED),
            **compare(preds, cards, top=top, actual=actual),
        }
    )


def _features_snapshot(run: dict[str, Any]) -> tuple[str | None, str | None]:
    """The snapshot the models read their inputs from: the run's own when it has usable 30-minute data, else
    the newest that has (the inputs are market history, not the run's output), else the run's own (models on
    daily inputs still price every order). Returns (snapshot, a note when it is not the run's own)."""
    from simp.analytics.tca_models import history_features, history_note
    from simp.data.lake.store import Lake
    from simp.runs.orchestrator import latest_snapshot

    root = Lake().root
    own = (run.get("data_snapshot_hashes") or {}).get("lake_snapshot")
    if own and history_features(own, root) is not None:
        return own, None
    latest = latest_snapshot()
    if latest and latest != own and history_features(latest, root) is not None:
        why = history_note(own) if own else "the run has no snapshot"
        return (
            latest,
            f"inputs from snapshot {latest[:12]}: the run's own has no usable 30-minute data ({why})",
        )
    return own, ("no snapshot has usable 30-minute data: only the models on daily inputs" if own else None)


@router.get("/orders/{pm_order_id}/cost-models")
def order_cost_models(pm_order_id: str, _: User = Depends(current_user)) -> dict[str, Any]:
    """Every cost model's estimate for one PM order (the lineage drawer): predicted bps and the average fill
    price it implies, next to what the order realised."""
    from simp.analytics.tca_models import compare, predict_run
    from simp.data.lake.store import Lake

    o = one("select run_id from pm_order where pm_order_id=:p", p=pm_order_id)
    if not o:
        raise HTTPException(404, "order not found")
    r = one("select data_snapshot_hashes from run where run_id=:r", r=o["run_id"])
    snap, note = _features_snapshot(r or {})
    if not snap:
        return {"available": False, "reason": "the run has no lake snapshot"}
    preds, cards = predict_run(o["run_id"], snap, Lake().root)
    row = preds.filter(pl.col("pm_order_id") == pm_order_id) if preds.height else preds
    if row.height == 0:
        return {"available": False, "reason": "no TCA row for this order (not executed)"}
    x = row.row(0, named=True)
    if not x["applicable"]:
        return {
            "available": False,
            "reason": f"{x['main_strategy']} order: the models price continuous trading only",
        }
    if not x.get("has_daily", x.get("has_features")):
        return {"available": False, "reason": "no daily inputs for this name and date"}
    s = 1.0 if x["side"] == "BUY" else -1.0
    arr = x.get("arrival_price")

    def price(b: float | None) -> float | None:
        return arr * (1 + s * b / 1e4) if arr and b is not None and math.isfinite(b) else None

    by = {c["name"]: c for c in cards}
    models = []
    for n, c in by.items():
        b = x.get(f"pred__{n}")
        ok = b is not None and math.isfinite(b)
        lab = ((c.get("scores") or {}).get("later days") or {}).get("MAE")
        models.append(
            {
                "name": n,
                "kind": c.get("kind"),
                "role": c.get("role", "estimate"),
                "needs_history": c.get("needs_history"),
                "monotone_in_size": c.get("monotone_in_size"),
                "lab_mae_bps": lab,
                "predicted_bps": b if ok else None,
                "predicted_price": price(b) if ok else None,
                "error_vwap_bps": (b - x["vwap_cost_bps"])
                if ok and x.get("vwap_cost_bps") is not None
                else None,
                "error_arrival_bps": (b - x["execution_bps"])
                if ok and x.get("execution_bps") is not None
                else None,
            }
        )
    est = [m for m in models if m["role"] == "estimate" and m["predicted_bps"] is not None]
    best_lab = min(
        (m for m in est if m["monotone_in_size"] and m["lab_mae_bps"] is not None),
        key=lambda m: m["lab_mae_bps"],
        default=None,
    )
    closest = min(
        (m for m in est if m["error_vwap_bps"] is not None),
        key=lambda m: abs(m["error_vwap_bps"]),
        default=None,
    )
    run_cmp = compare(preds, cards, top=0)
    return clean_json(
        {
            "available": True,
            "side": x["side"],
            "arrival_price": arr,
            "start_bucket": x["start_bucket"],
            "realised": {"vwap_bps": x.get("vwap_cost_bps"), "arrival_bps": x.get("execution_bps")},
            "has_history": x.get("has_history"),
            "snapshot_note": note,
            "best_lab_model": best_lab["name"] if best_lab else None,
            "closest_model": closest["name"] if closest else None,
            "run_best_model": run_cmp.get("best"),
            "models": models,
        }
    )
