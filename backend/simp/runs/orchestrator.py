"""Run lifecycle: submit -> prepare data -> simulate -> analyse -> DONE / FAILED.

A run is fully described by its config, the data snapshot hashes (lake snapshot, corporate-
action review set, desk policy) and the git SHA. ``output_hash`` hashes the business content
of NAV, orders and fills (not ids), so ``simp replay`` can prove bit-for-bit reproduction.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
import traceback
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import structlog
from sqlalchemy import select, update

from simp.analytics.fund import concentration_by_date, fund_report
from simp.analytics.tca import build_tca
from simp.config.run_config import FlowConfig, RunConfig
from simp.data.lake.store import Lake
from simp.data.market import load_market
from simp.db import schema as S
from simp.db.session import bulk_insert, clean_json, get_engine
from simp.desk.policy import DeskPolicy, load_policy
from simp.domain.enums import RunStatus
from simp.domain.ids import run_id_for
from simp.errors import DataMissingError, SimpError
from simp.runs.engine import Engine, EngineOutput
from simp.settings import get_settings

log = structlog.get_logger(__name__)


def code_version() -> str:
    v = os.environ.get("SIMP_CODE_VERSION")
    if v:
        return v
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,  # noqa: S607
            cwd=Path(__file__).parent,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--", "."],
            capture_output=True,
            text=True,  # noqa: S607
            cwd=Path(__file__).parents[1],
        ).stdout.strip()
        return sha + ("-dirty" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unversioned"


def _now() -> datetime:
    return datetime.now(UTC)


def emit(run_id: str, kind: str, payload: dict[str, Any]) -> None:
    with get_engine().begin() as c:
        c.execute(
            S.run_event.insert().values(run_id=run_id, ts=_now(), kind=kind, payload=clean_json(payload))
        )


def _set(run_id: str, **vals: Any) -> None:
    with get_engine().begin() as c:
        c.execute(
            update(S.run)
            .where(S.run.c.run_id == run_id)
            .values(**{k: clean_json(v) if isinstance(v, dict) else v for k, v in vals.items()})
        )


# ---------------------------------------------------------------------------- inputs
def ca_reviews() -> tuple[dict[tuple[int, str, str], str], str]:
    with get_engine().connect() as c:
        rows = c.execute(
            select(
                S.corporate_action.c.permno,
                S.corporate_action.c.ex_date,
                S.corporate_action.c.type,
                S.corporate_action.c.review_status,
            )
        ).all()
    d = {(int(p), e.isoformat(), t): s for p, e, t, s in rows}
    h = hashlib.sha256(
        json.dumps(sorted((f"{k[0]}|{k[1]}|{k[2]}", v) for k, v in d.items())).encode()
    ).hexdigest()
    return d, h


def desk_policy_for(name: str) -> tuple[DeskPolicy, str]:
    with get_engine().connect() as c:
        row = c.execute(select(S.desk_policy.c.yaml).where(S.desk_policy.c.name == name)).first()
    if row:
        text = row[0]
        pol = load_policy(text)
    else:
        from simp.desk.policy import POLICY_DIR

        text = (POLICY_DIR / f"{name}.yaml").read_text()
        pol = load_policy(name)
    return pol, hashlib.sha256(text.encode()).hexdigest()


def latest_snapshot() -> str:
    """The newest snapshot, restricted to live (non-SYNTHETIC) data when SIMP_DATA_SOURCE=live,
    so a synthetic pull made for testing can never be picked up by a live run."""
    lake = Lake()
    snaps = lake.snapshots()
    if not snaps:
        raise DataMissingError("no data snapshot in the lake — run `simp data pull` (or Data -> Pull) first")
    if get_settings().data_source == "live":

        def label(s: dict[str, Any]) -> str:
            try:
                return str(lake.manifest_for(str(s["snapshot_hash"]), "crsp", "dsf_v2")["data_label"])
            except Exception:  # noqa: BLE001 - an unreadable snapshot is simply not a candidate
                return "SYNTHETIC"

        live = [s for s in snaps if label(s) != "SYNTHETIC"]
        if not live:
            raise DataMissingError(
                "SIMP_DATA_SOURCE=live but the lake has only synthetic snapshots: run "
                "`simp data pull --source live --reuse-crsp ...` first"
            )
        snaps = live
    return str(snaps[-1]["snapshot_hash"])


# ---------------------------------------------------------------------------- submit
def submit(cfg: RunConfig, user: str = "cli", *, enqueue: bool = True) -> str:
    if cfg.data_snapshot is None:
        cfg = cfg.model_copy(update={"data_snapshot": latest_snapshot()})
    Lake().snapshot(cfg.data_snapshot or "")  # raises if missing
    cfg = resolve_fill_surface(cfg)
    cfg = resolve_cost_model(cfg)
    cfg = resolve_book_files(cfg)
    h = cfg.config_hash()
    run_id = run_id_for(h, f"{time.time_ns()}:{user}")
    with get_engine().begin() as c:
        if c.execute(select(S.fund.c.fund_id).where(S.fund.c.fund_id == cfg.fund_id)).first() is None:
            c.execute(
                S.fund.insert().values(
                    fund_id=cfg.fund_id,
                    name=cfg.name,
                    strategy_type={"synthetic_generator": "SYNTHETIC", "index_replication": "INDEX"}.get(
                        cfg.strategy, "ACTIVE"
                    ),
                    base_ccy="USD",
                    benchmark_id=cfg.benchmark,
                    inception_date=cfg.window.bootstrap,
                    initial_aum=cfg.initial_aum,
                    cash_buffer_bps=cfg.flows.cash_buffer_bps,
                    fee_bps=cfg.fee_bps,
                )
            )
        c.execute(
            S.run.insert().values(
                run_id=run_id,
                fund_id=cfg.fund_id,
                name=cfg.label or cfg.name,
                config=json.loads(cfg.model_dump_json()),
                config_hash=h,
                code_version=code_version(),
                status=RunStatus.QUEUED,
                stage="queued",
                progress=0.0,
                submitted_by=user,
                submitted_at=_now(),
                study_id=cfg.study_id,
                study_step=cfg.study_step,
            )
        )
    emit(run_id, "stage", {"stage": "queued", "config_hash": h})
    if enqueue:
        dispatch(run_id)
    return run_id


def resolve_fill_surface(cfg: RunConfig) -> RunConfig:
    """Pin the surface a ``fill.model = surface`` run uses (the latest registered one unless given)."""
    if cfg.fill.model != "surface":
        return cfg
    from simp.data.fill_surface import FillSurface, latest

    root = Lake().root
    sha = cfg.fill.surface or latest(root)
    if sha is None:
        raise DataMissingError(
            "fill.model = surface but no fill surface is registered: "
            "`simp data register-fill-surface <simp_fill_model.zip>` (research/fill_model, notebook 03)"
        )
    FillSurface.load(sha, root)  # raises if missing or changed
    return cfg.model_copy(update={"fill": cfg.fill.model_copy(update={"surface": sha})})


def resolve_cost_model(cfg: RunConfig) -> RunConfig:
    """Pin the learned cost model a ``cost.model = learned`` run charges: the newest registration of
    ``cost.learned`` unless ``cost.learned_sha`` is given (simp/analytics/tca_models.py)."""
    if cfg.cost.model != "learned":
        return cfg
    from simp.analytics.tca_models import builtin_models, latest_by_name, load

    root = Lake().root
    if cfg.cost.learned in {c["name"] for c, _ in builtin_models()}:
        raise DataMissingError(
            f"cost.learned = {cfg.cost.learned} is SIMP's own formula: use cost.model = formula"
        )
    sha = cfg.cost.learned_sha
    if sha is None:
        cards = [c for c in latest_by_name(root) if c["name"] == cfg.cost.learned]
        if not cards:
            raise DataMissingError(
                f"no cost model named {cfg.cost.learned} is registered: "
                "`simp data register-tca-models ../research/tca_model/models` (notebook 03), "
                "listed by `simp data tca-models`"
            )
        sha = str(cards[0]["sha256"])
    m = load(sha, root)  # raises if missing or changed
    if m.meta.get("role") == "range":
        raise DataMissingError(f"{m.name} is a percentile (range) model, not a cost estimate")
    return cfg.model_copy(
        update={"cost": cfg.cost.model_copy(update={"learned_sha": sha, "learned": m.name})}
    )


def resolve_book_files(cfg: RunConfig) -> RunConfig:
    """Pin each file book's model-portfolio CSV by sha256 (the engine refuses a changed file)."""
    if not any(b.source == "file" for b in cfg.books):
        return cfg
    from simp.strategies.books.active_book import file_sha256, resolve_book_file

    books = []
    for b in cfg.books:
        if b.source == "file":
            if not resolve_book_file(str(b.file)).exists():
                raise DataMissingError(f"book {b.book_id}: model-portfolio file {b.file} not found")
            b = b.model_copy(update={"file_sha256": b.file_sha256 or file_sha256(str(b.file))})
        books.append(b)
    return cfg.model_copy(update={"books": books})


def paper_run(cfg: RunConfig, md: Any, run_id: str, reviews: Any, policy: DeskPolicy) -> EngineOutput | None:
    """The costless paper portfolio for the same PM decisions (analytics only)."""
    if not cfg.paper or cfg.strategy == "synthetic_generator":
        return None
    from simp.config.run_config import FillModelParams
    from simp.domain.enums import ExecutionModel

    pcfg = cfg.model_copy(update={"execution_model": ExecutionModel.T0, "fill": FillModelParams()})
    return Engine(pcfg, md, run_id, ca_reviews=reviews, policy=policy, paper=True).run()


def dispatch(run_id: str) -> None:
    if get_settings().queue == "inline":
        threading.Thread(target=execute_safely, args=(run_id,), daemon=True, name=f"run-{run_id}").start()
    else:
        from simp.runs.worker import run_actor

        run_actor.send(run_id)


def execute_safely(run_id: str) -> None:
    try:
        execute(run_id)
    except Exception:  # noqa: BLE001 - recorded on the run row by execute(); the thread has nowhere to re-raise
        log.error("run.failed", run_id=run_id)


# ---------------------------------------------------------------------------- T2 bars
def _t2_bar_cache(run_id: str, cfg: RunConfig, lake: Lake, snap: str, md: Any) -> Any:
    """T2 on live data: attach the on-demand Trades Plus bar cache, prefetching (in one batch)
    the orders of the fund's latest finished run, since most of them recur in this one."""
    from simp.data import t2_bars

    if str(cfg.execution_model) != "T2" or md.data_label == "SYNTHETIC":
        return None
    ok, why = t2_bars.available()
    if not ok:
        if md.bars:
            emit(run_id, "log", {"msg": f"T2: using snapshot bars only ({why})"})
            return None
        return None  # the executor refuses T2 with the manual steps
    cache = t2_bars.BarCache(
        lake,
        lake.read(snap, "derived", "security_map"),
        lake.read(snap, "bmll", "reference_listing"),
        log=lambda m: emit(run_id, "log", {"msg": m}),
        crsp=lake.read(snap, "crsp", "stksecurityinfohist"),
    )
    md.bar_loader = cache.loader(md)
    prior = t2_bars.prior_run(cfg.fund_id, run_id)
    if prior is not None:
        everything = t2_bars.run_pairs(prior)
        pairs = t2_bars.in_window(everything, cfg.window.bootstrap, cfg.window.end)
        emit(
            run_id,
            "log",
            {
                "msg": f"T2: prefetch from run {prior}: {pairs.height} of {everything.height} (date, name) pairs "
                f"fall in this run's window {cfg.window.bootstrap} .. {cfg.window.end}"
            },
        )
        if pairs.height:
            _set(run_id, stage="fetch_bars")
            emit(run_id, "stage", {"stage": "fetch_bars"})
            n = cache.ensure(pairs)
            cache.skipped.clear()  # a prefetch is a guess; only pairs this run trades count as skipped
            emit(run_id, "log", {"msg": f"T2: prefetch from run {prior}: {n} new (date, name) pairs cached"})
            _set(run_id, stage="simulate")
            emit(run_id, "stage", {"stage": "simulate"})
    return cache


# ---------------------------------------------------------------------------- execute
def execute(run_id: str) -> str:
    structlog.contextvars.bind_contextvars(run_id=run_id)
    with get_engine().connect() as c:
        row = c.execute(select(S.run).where(S.run.c.run_id == run_id)).mappings().one()
    cfg = RunConfig.model_validate(row["config"])
    session_box: dict[str, str | None] = {"session": None}
    t0 = time.time()
    try:
        _set(run_id, status=RunStatus.PREPARING, stage="data_check", started_at=_now())
        emit(run_id, "stage", {"stage": "data_check"})
        lake = Lake()
        snap = cfg.data_snapshot or latest_snapshot()
        lake.verify_snapshot(snap)
        md = load_market(snap, str(lake.root))
        reviews, rh = ca_reviews()
        policy, ph = desk_policy_for(cfg.desk_policy)
        policy = _patched_policy(policy, cfg)
        hashes = {"lake_snapshot": snap, "ca_reviews": rh, "desk_policy": ph, "data_label": md.data_label}
        _set(run_id, data_snapshot_hashes=hashes, data_label=md.data_label, stage="mapping")
        emit(run_id, "stage", {"stage": "mapping"})
        coverage = mapping_coverage(md)
        emit(
            run_id,
            "log",
            {
                "msg": f"BMLL mapping: {coverage['mapped_names']}/{coverage['names']} names mapped, "
                f"{coverage['unmapped_member_weight']:.4%} of index weight unmapped"
            },
        )
        if cfg.fill.model == "surface" and cfg.fill.surface:
            hashes |= {"fill_surface": cfg.fill.surface}
        if cfg.cost.model == "learned" and cfg.cost.learned_sha:
            hashes |= {"cost_model": cfg.cost.learned_sha}
            _set(run_id, data_snapshot_hashes=hashes)
        if cfg.fill.model != "always":
            fi = md.fill
            msg = (
                f"fill model {cfg.fill.model}: BMLL fill behaviour for {int(fi.day_ok.sum()):,} name-days, "
                f"30-minute buckets for {fi.sessions_with_book} sessions"
                if fi is not None
                else f"fill model {cfg.fill.model}: this snapshot has no BMLL fill behaviour "
                "(puller.py --fill); priors are used and every posting is flagged NO_BMLL_FILL_DATA"
            )
            emit(run_id, "log", {"msg": msg})
        _set(run_id, status=RunStatus.RUNNING, stage="simulate")
        emit(run_id, "stage", {"stage": "simulate"})

        last = [0.0]

        def progress(p: dict[str, Any]) -> None:
            session_box["session"] = p["session"]
            frac = p["i"] / max(p["n"] - 1, 1)
            if time.time() - last[0] > 0.4 or frac >= 1:
                last[0] = time.time()
                _set(run_id, progress=frac)
                emit(run_id, "progress", p)

        bar_cache = _t2_bar_cache(run_id, cfg, lake, snap, md)
        eng = Engine(
            cfg, md, run_id, progress=progress, ca_reviews=reviews, policy=policy, bar_cache=bar_cache
        )
        out = eng.run()
        if bar_cache is not None:
            hashes |= {"t2_bars": bar_cache.audit_hash(), "t2_bar_files": str(len(bar_cache.used))}
            if bar_cache.skipped:  # BMLL quota ran out: these intraday orders used the daily-VWAP fallback
                hashes |= {"t2_bars_skipped": str(len(bar_cache.skipped))}
                emit(
                    run_id,
                    "log",
                    {
                        "msg": f"T2: {len(bar_cache.skipped)} (date, name) pairs had no minute bars (BMLL quota "
                        "reached) and were priced from daily VWAP; rerun after the quota resets for full T2"
                    },
                )
            _set(run_id, data_snapshot_hashes=hashes)
        t_sim = time.time() - t0
        _set(run_id, status=RunStatus.ANALYSING, stage="analyse", progress=1.0)
        emit(run_id, "stage", {"stage": "analyse", "sim_seconds": round(t_sim, 2)})
        tca_rows, rep_rows = build_tca(out, md, cfg.cost, str(cfg.timing.rule))
        from simp.analytics.books import book_daily_rows, book_reports

        paper = paper_run(cfg, md, run_id, reviews, policy)
        persist(run_id, out, tca_rows, rep_rows, book_daily_rows(run_id, out, paper))
        audit = lineage_audit(run_id)
        nav = [asdict(r) for r in out.nav]
        summary = build_summary(cfg, out, nav, tca_rows, coverage, audit, md.data_label)
        summary["books"] = clean_json(book_reports(cfg, md, out, paper, tca_rows))
        if any(b.source == "file" for b in cfg.books):
            hashes |= {f"book_file:{b.book_id}": str(b.file_sha256) for b in cfg.books if b.source == "file"}
            _set(run_id, data_snapshot_hashes=hashes)
        summary["timing"] = {"simulate_s": round(t_sim, 2), "total_s": round(time.time() - t0, 2)}
        oh = output_hash(out)
        _set(run_id, status=RunStatus.DONE, stage="done", finished_at=_now(), summary=summary, output_hash=oh)
        emit(run_id, "done", {"output_hash": oh, "seconds": round(time.time() - t0, 2)})
        log.info("run.done", output_hash=oh, seconds=round(time.time() - t0, 2))
        return oh
    # BaseException: a Rust panic inside polars/pyarrow (pyo3 PanicException) is not an
    # Exception; without this the run row stays PREPARING/RUNNING forever. Always re-raised.
    except BaseException as e:
        err = {
            "type": type(e).__name__,
            "message": str(e),
            "session": str(getattr(e, "session", None) or session_box["session"]),
            "expected": isinstance(e, SimpError),
            "traceback": traceback.format_exc()[-6000:],
        }
        _set(run_id, status=RunStatus.FAILED, stage="failed", finished_at=_now(), error=err)
        emit(run_id, "error", err)
        raise
    finally:
        structlog.contextvars.unbind_contextvars("run_id")


def _patched_policy(policy: DeskPolicy, cfg: RunConfig) -> DeskPolicy:
    share = cfg.cost.model_dump().get("moc_auction_share")
    if share is None:
        return policy
    data = policy.model_dump()
    for r in data["rules"]:
        if r["when"].get("max_pct_expected_auction") is not None:
            r["when"]["max_pct_expected_auction"] = share
        for leg in r["then"]:
            if leg.get("pct_expected_auction") is not None:
                leg["pct_expected_auction"] = share
    return DeskPolicy.model_validate(data)


def mapping_coverage(md: Any) -> dict[str, Any]:
    names = int(md.N)
    mapped = int(md.mapped.sum())
    last = md.D - 1
    cap = np.nan_to_num(md.shrout * md.prc)
    mem = md.member
    wt = (cap * mem * (~md.mapped)[None, :]).sum(1) / np.maximum((cap * mem).sum(1), 1)
    return {
        "names": names,
        "mapped_names": mapped,
        "unmapped_permnos": [int(p) for p in md.permnos[~md.mapped]],
        "unmapped_member_weight": float(np.nanmax(wt)),
        "unmapped_member_weight_last": float(wt[last]),
    }


# ---------------------------------------------------------------------------- persistence
RUN_TABLES_CHILD_FIRST = [
    "reprice",
    "tca_order",
    "ca_event",
    "netting",
    "position_daily",
    "nav_daily",
    "flow",
    "ledger_entry",
    "fill",
    "child_order",
    "trader_order",
    "program",
    "pm_order",
    "target_weight",
    "decision",
    "run_event",
]


def delete_run(run_id: str) -> None:
    """Delete a run and everything it produced, child tables first (fast: every table is
    indexed by run_id), instead of relying on cascades."""
    from sqlalchemy import text

    with get_engine().begin() as c:
        for t in RUN_TABLES_CHILD_FIRST:
            c.execute(text(f"delete from {t} where run_id=:r"), {"r": run_id})  # noqa: S608 - fixed table list
        c.execute(text("delete from run where run_id=:r"), {"r": run_id})


def persist(
    run_id: str,
    out: EngineOutput,
    tca_rows: list[dict[str, Any]],
    rep_rows: list[dict[str, Any]],
    book_rows: list[dict[str, Any]] | None = None,
) -> None:
    eng = get_engine()
    bulk_insert(
        eng,
        S.decision,
        [
            "decision_id",
            "run_id",
            "fund_id",
            "decision_type",
            "snapshot_date",
            "effective_date",
            "decision_ts",
            "target_weights_ref",
        ],
        [
            (
                d.decision_id,
                d.run_id,
                d.fund_id,
                d.decision_type,
                d.snapshot_date,
                d.effective_date,
                d.decision_ts,
                d.target_weights_ref,
            )
            for d in out.decisions
        ],
    )
    bulk_insert(
        eng,
        S.target_weight,
        ["run_id", "decision_id", "permno", "weight", "weight_source", "excluded_flag", "exclusion_reason"],
        [
            (
                t.run_id,
                t.decision_id,
                t.permno,
                t.weight,
                t.weight_source,
                t.excluded_flag,
                t.exclusion_reason,
            )
            for t in out.target_weights
        ],
    )
    cols = [
        "pm_order_id",
        "run_id",
        "fund_id",
        "decision_id",
        "permno",
        "listing_id",
        "side",
        "quantity",
        "reason",
        "decision_ts",
        "decision_price",
        "decision_price_source",
        "instruction",
        "deadline_ts",
        "urgency",
        "limit_price",
        "status",
        "created_by",
        "exec_date",
        "quantity_adjustment_factor",
        "filled_qty",
        "answer_key",
        "flags",
        "book_id",
        "alpha_half_life_days",
    ]
    bulk_insert(eng, S.pm_order, cols, [tuple(getattr(o, c) for c in cols) for o in out.pm_orders])
    bulk_insert(
        eng,
        S.program,
        ["program_id", "run_id", "broker_id", "trade_date", "n_orders", "notional", "fee_bps"],
        [
            (p.program_id, p.run_id, p.broker_id, p.trade_date, p.n_orders, p.notional, p.fee_bps)
            for p in out.programs
        ],
    )
    cols = [
        "trader_order_id",
        "pm_order_id",
        "run_id",
        "desk_id",
        "strategy",
        "program_id",
        "broker_id",
        "quantity",
        "filled_qty",
        "start_ts",
        "end_ts",
        "arrival_price",
        "params",
        "status",
        "commission_bps",
    ]
    bulk_insert(eng, S.trader_order, cols, [tuple(getattr(t, c) for c in cols) for t in out.trader_orders])
    cols = [
        "child_order_id",
        "trader_order_id",
        "run_id",
        "broker_id",
        "venue_mic",
        "order_type",
        "quantity",
        "limit_price",
        "sent_ts",
        "tif",
        "status",
        "fill_estimate",
    ]
    bulk_insert(eng, S.child_order, cols, [tuple(getattr(c_, c) for c in cols) for c_ in out.children])
    cols = [
        "fill_id",
        "child_order_id",
        "trader_order_id",
        "pm_order_id",
        "run_id",
        "broker_id",
        "venue_mic",
        "exec_ts",
        "price",
        "quantity",
        "liquidity",
        "market_state",
        "fees_usd",
        "commission_usd",
        "fill_model",
        "ref_snapshot",
        "permno",
        "side",
    ]
    bulk_insert(eng, S.fill, cols, [tuple(getattr(f, c) for c in cols) for f in out.fills])
    cols = [
        "entry_id",
        "run_id",
        "fund_id",
        "ts",
        "account",
        "permno",
        "amount",
        "quantity",
        "ref_type",
        "ref_id",
    ]
    bulk_insert(eng, S.ledger_entry, cols, [tuple(getattr(e, c) for c in cols) for e in out.ledger])
    cols = [
        "flow_id",
        "run_id",
        "fund_id",
        "date",
        "amount_usd",
        "units",
        "unit_nav_used",
        "generator_seed",
        "is_jump",
    ]
    bulk_insert(eng, S.flow, cols, [tuple(getattr(f, c) for c in cols) for f in out.flows])
    cols = [
        "run_id",
        "fund_id",
        "date",
        "cash",
        "equity_value",
        "receivables",
        "payables",
        "nav",
        "units",
        "unit_nav",
        "fund_return",
        "gross_return",
        "flow_usd",
        "bench_return_tr",
        "bench_return_pr",
        "bench_return_official",
        "cash_weight",
        "fees_usd",
        "trading_cost_usd",
    ]
    bulk_insert(eng, S.nav_daily, cols, [tuple(getattr(r, c) for c in cols) for r in out.nav])
    bulk_insert(
        eng,
        S.position_daily,
        ["run_id", "date", "permno", "shares", "close_price", "market_value", "split_factor_applied"],
        out.positions,
    )
    bulk_insert(
        eng,
        S.netting,
        ["run_id", "date", "permno", "crossed_shares", "saved_notional", "reasons"],
        [
            (run_id, n["date"], n["permno"], n["crossed_shares"], n["saved_notional"], n["reasons"])
            for n in out.netting
        ],
    )
    bulk_insert(
        eng,
        S.ca_event,
        ["run_id", "date", "permno", "kind", "shares", "amount", "factor", "booked", "provisional"],
        [
            (
                run_id,
                e["date"],
                e["permno"],
                e["kind"],
                e["shares"],
                e["amount"],
                e["factor"],
                e["booked"],
                e.get("provisional", False),
            )
            for e in out.ca_events
        ],
    )
    if book_rows:
        cols = list(book_rows[0].keys())
        bulk_insert(eng, S.book_daily, cols, [tuple(r[c] for c in cols) for r in book_rows])
    if tca_rows:
        cols = list(tca_rows[0].keys())
        bulk_insert(eng, S.tca_order, cols, [tuple(r[c] for c in cols) for r in tca_rows])
    if rep_rows:
        cols = list(rep_rows[0].keys())
        bulk_insert(eng, S.reprice, cols, [tuple(r[c] for c in cols) for r in rep_rows])


def lineage_audit(run_id: str) -> dict[str, Any]:
    """Spec: 100% of fills link to a trader order and a PM order; quantities never overrun;
    timestamps run forward."""
    q = {
        "fills": "select count(*) from fill where run_id=:r",
        "orphan_fills": "select count(*) from fill f left join trader_order t using (trader_order_id) left join pm_order p "
        "on p.pm_order_id=t.pm_order_id where f.run_id=:r and (t.trader_order_id is null or p.pm_order_id is null)",
        "fill_overruns": "select count(*) from (select t.trader_order_id from trader_order t join fill f using (trader_order_id) "
        "where t.run_id=:r group by t.trader_order_id, t.quantity having sum(f.quantity) > t.quantity + 1e-6) x",
        "trader_overruns": "select count(*) from (select p.pm_order_id from pm_order p join trader_order t using (pm_order_id) "
        "where p.run_id=:r group by p.pm_order_id, p.quantity, p.quantity_adjustment_factor "
        "having sum(t.quantity) > p.quantity * p.quantity_adjustment_factor + 1e-6) x",
        "ts_violations": "select count(*) from fill f join child_order c using (child_order_id) join trader_order t "
        "on t.trader_order_id=f.trader_order_id join pm_order p on p.pm_order_id=t.pm_order_id where f.run_id=:r and "
        "not (p.decision_ts <= t.start_ts and t.start_ts <= c.sent_ts and c.sent_ts <= f.exec_ts and f.exec_ts <= t.end_ts)",
        "unexplained_leftovers": "select count(*) from trader_order where run_id=:r and filled_qty < quantity - 1e-6 "
        "and status not in ('CANCELLED','EXPIRED')",
    }
    from sqlalchemy import text

    with get_engine().connect() as c:
        res = {k: int(c.execute(text(v), {"r": run_id}).scalar() or 0) for k, v in q.items()}
    res["lineage_complete"] = res["orphan_fills"] == 0
    res["passed"] = all(
        res[k] == 0
        for k in (
            "orphan_fills",
            "fill_overruns",
            "trader_overruns",
            "ts_violations",
            "unexplained_leftovers",
        )
    )
    if not res["passed"]:
        from simp.errors import OrderInvariantError

        raise OrderInvariantError(f"order-chain audit failed: {res}")
    return res


def build_summary(
    cfg: RunConfig,
    out: EngineOutput,
    nav: list[dict[str, Any]],
    tca_rows: list[dict[str, Any]],
    coverage: dict[str, Any],
    audit: dict[str, Any],
    label: str,
) -> dict[str, Any]:
    import polars as pl

    from simp.analytics.aggregate import cost_frame, fallback_report, summarise

    fr = (
        fund_report(nav, cfg.window.start, cfg.benchmark)
        if cfg.strategy != "synthetic_generator"
        else {"available": False}
    )
    tca = pl.DataFrame(tca_rows, infer_schema_length=None) if tca_rows else pl.DataFrame()
    tca_sum: dict[str, Any] = {}
    if tca.height:
        empty = pl.DataFrame({"pm_order_id": []})
        for m in ("exec", "is", "slip_benchmark"):
            tca_sum[m] = summarise(cost_frame(tca, empty, "ACTUAL", m), n_boot=500)
        tca_sum["fallbacks"] = fallback_report(tca)
        traded = float(tca["exec_notional"].sum())
        unm = set(coverage["unmapped_permnos"])
        un_traded = (
            float(tca.filter(pl.col("permno").is_in(list(unm)))["exec_notional"].sum()) if unm else 0.0
        )
        coverage["traded_notional_mapped_share"] = 1 - un_traded / traded if traded else 1.0
    avg_nav = float(np.mean([r["nav"] for r in nav])) if nav else 0.0
    saved = float(sum(n["saved_notional"] for n in out.netting))
    prov = [e for e in out.ca_events if e["kind"] == "CD" and e.get("provisional")]
    summ = {
        "data_label": label,
        "fund": fr,
        "tca": tca_sum,
        "mapping": coverage,
        "audit": audit,
        "counts": {
            "decisions": len(out.decisions),
            "pm_orders": len(out.pm_orders),
            "trader_orders": len(out.trader_orders),
            "child_orders": len(out.children),
            "fills": len(out.fills),
            "flows": len(out.flows),
            "programs": len(out.programs),
            "ledger_entries": len(out.ledger),
        },
        "netting": {
            "events": len(out.netting),
            "saved_notional": saved,
            "saved_bps_of_nav": saved / avg_nav * 1e4 if avg_nav else 0.0,
        },
        "excluded_weight": {str(k): v for k, v in sorted(out.excluded_weight.items())},
        "flags": out.flags,
        "provisional_dividends": {
            "events": len(prov),
            "booked": sum(1 for e in prov if e["booked"]),
            "usd": float(sum(e["amount"] for e in prov)),
            "by_security": _by_sec(prov),
        },
        "concentration": concentration_by_date(tca_rows) if tca_rows else [],
        "fill": _fill_summary(cfg, out, tca_rows),
        "cost_model": _cost_model_summary(cfg, out),
    }
    return clean_json(summ)


def _cost_model_summary(cfg: RunConfig, out: EngineOutput) -> dict[str, Any]:
    """What continuous orders were charged: SIMP's formula, or a learned model (T1: as each order's cost; T2: as
    the depth cost beyond the touch, on top of the real minute prices) and how many orders fell back."""
    if cfg.cost.model != "learned":
        return {"model": "formula"}
    learned: set[str] = set()
    fallback: set[str] = set()
    for f in out.fills:
        r = f.ref_snapshot or {}
        if "learned_bps" in r:
            learned.add(f.trader_order_id)
        elif "COST_MODEL_FALLBACK" in (r.get("flags") or []):
            fallback.add(f.trader_order_id)
    n = len(learned) + len(fallback)
    return {
        "model": "learned",
        "name": cfg.cost.learned,
        "sha256": cfg.cost.learned_sha,
        "charged_as": "depth beyond the touch" if str(cfg.execution_model) == "T2" else "order cost",
        "add_t1_impact": cfg.cost.learned_add_t1_impact,
        "priced_orders": len(learned),
        "fallback_orders": len(fallback),
        "fallback_share": len(fallback) / n if n else 0.0,
    }


def _fill_summary(cfg: RunConfig, out: EngineOutput, tca_rows: list[dict[str, Any]]) -> dict[str, Any]:
    from simp.analytics.fill import fill_report, posting_rows

    strat = {t.trader_order_id: str(t.strategy) for t in out.trader_orders}
    brk = {t.trader_order_id: str(t.broker_id) for t in out.trader_orders}
    rep = fill_report(posting_rows(out.children, strat, brk), tca_rows, cfg.fill.model)
    return {**rep, "params": cfg.fill.model_dump()}


def _by_sec(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    agg: dict[int, dict[str, Any]] = {}
    for e in events:
        a = agg.setdefault(e["permno"], {"permno": e["permno"], "events": 0, "usd": 0.0})
        a["events"] += 1
        a["usd"] += float(e["amount"])
    return sorted(agg.values(), key=lambda x: -x["usd"])


def output_hash(out: EngineOutput) -> str:
    h = hashlib.sha256()
    for r in out.nav:
        h.update(f"{r.date}|{r.nav:.6f}|{r.units:.8f}|{r.cash:.6f}\n".encode())
    for o in out.pm_orders:
        h.update(
            f"{o.exec_date}|{o.permno}|{o.side}|{o.quantity:.4f}|{o.reason}|{o.status}|{o.filled_qty:.4f}\n".encode()
        )
    for f in sorted(out.fills, key=lambda f: (f.exec_ts, f.permno, f.side, f.quantity, f.price, f.venue_mic)):
        h.update(
            f"{f.exec_ts.isoformat()}|{f.permno}|{f.side}|{f.quantity:.4f}|{f.price:.6f}|{f.venue_mic}|{f.fill_model}\n".encode()
        )
    return h.hexdigest()


# ---------------------------------------------------------------------------- studies
CHAIN_STEPS: list[tuple[str, dict[str, Any]]] = [
    (
        "baseline: handoff timing, T0, no flows, no fee",
        {
            "timing": {"rule": "HANDOFF"},
            "execution_model": "T0",
            "flows": FlowConfig.from_preset("none").model_dump(),
            "fee_bps": 0.0,
        },
    ),
    ("+ effective-date timing", {"timing": {"rule": "EFFECTIVE_DATE"}}),
    ("+ investor flows", {"flows": FlowConfig().model_dump()}),
    ("+ execution costs (T1)", {"execution_model": "T1"}),
    ("+ management fee", {"fee_bps": 3.0}),
    ("+ keep securities with approved corporate actions", {"exclusion_policy": "keep_securities"}),
]


def _merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    out = dict(a)
    for k, v in b.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def sensitivity_steps(kind: str) -> list[tuple[str, dict[str, Any]]]:
    if kind == "dividend_rule":
        return [
            ("provisional dividend rule ON", {"provisional_dividends": True}),
            ("provisional dividend rule OFF", {"provisional_dividends": False}),
        ]
    if kind == "exclusions":
        return [
            ("exclude_securities", {"exclusion_policy": "exclude_securities"}),
            ("keep_securities", {"exclusion_policy": "keep_securities"}),
        ]
    if kind == "cost_params":
        steps: list[tuple[str, dict[str, Any]]] = [("base", {})]
        for p in ("Y", "kappa", "beta"):
            for m in (0.5, 1.5):
                base = {"Y": 0.7, "kappa": 0.5, "beta": 0.5}[p]
                steps.append((f"{p} x{m}", {"cost": {p: base * m}}))
        for share in (0.02, 0.10):
            steps.append((f"MOC auction share {share:.0%}", {"cost": {"moc_auction_share": share}}))
        return steps
    if kind == "fill_model":
        return [
            ("every passive order fills (no fill model)", {"fill": {"model": "always"}}),
            ("BMLL empirical fill probability (60 s)", {"fill": {"model": "bmll_empirical"}}),
            ("queue model calibrated to BMLL", {"fill": {"model": "queue"}}),
            ("queue model, unfilled quantity expires", {"fill": {"model": "queue", "unfilled": "expire"}}),
            ("queue model, posted one level behind", {"fill": {"model": "queue", "level": 2}}),
            *(
                [("Lab-trained surface (Phase 3)", {"fill": {"model": "surface"}})]
                if _has_fill_surface()
                else []
            ),
        ]
    if kind == "flow_regime":
        return [
            (
                f"sigma {s} bps, buffer {b} bps",
                {"flows": {"sigma_bps": float(s), "cash_buffer_bps": float(b)}},
            )
            for s in (5, 10, 25)
            for b in (10, 50)
        ]
    raise ValueError(f"unknown sensitivity {kind}")


def _has_fill_surface() -> bool:
    from simp.data.fill_surface import latest

    return latest(Lake().root) is not None


def submit_study(kind: str, base: RunConfig, user: str, name: str | None = None) -> tuple[str, list[str]]:
    from simp.domain.ids import ulid_from

    sid = ulid_from(
        _now(), int.from_bytes(hashlib.sha256(f"{kind}{time.time_ns()}".encode()).digest()[:10], "big")
    )
    steps: list[tuple[str, dict[str, Any]]]
    if kind == "counterfactual_chain":
        steps, cumulative = CHAIN_STEPS, True
    else:
        steps, cumulative = sensitivity_steps(kind), False
    with get_engine().begin() as c:
        c.execute(
            S.study.insert().values(
                study_id=sid,
                kind=kind,
                name=name or kind.replace("_", " "),
                base_config=json.loads(base.model_dump_json()),
                steps=[{"label": lbl, "overrides": ov} for lbl, ov in steps],
                created_by=user,
                created_at=_now(),
            )
        )
    run_ids = []
    cfgd = json.loads(base.model_dump_json())
    for k, (lbl, ov) in enumerate(steps):
        cfgd = _merge(cfgd, ov) if cumulative else _merge(json.loads(base.model_dump_json()), ov)
        cfgd.update({"study_id": sid, "study_step": k, "label": f"{name or kind}: {lbl}"})
        run_ids.append(submit(RunConfig.model_validate(cfgd), user))
    return sid, run_ids
