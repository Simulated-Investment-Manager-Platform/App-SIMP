"""Probability of fill (Phases 0-2): special functions, model properties, the calibration's
known answer, executor behaviour, LOC limits, fill TCA, sample plans and config hashing."""

from __future__ import annotations

import dataclasses
import math
from datetime import date, time

import numpy as np
import polars as pl
import pytest

from simp.analytics.fill import fill_report, posting_rows
from simp.analytics.tca import build_tca
from simp.config.run_config import FillModelParams, RunConfig
from simp.execution.fill_prob import (
    BMLL_HORIZON_S,
    EmpiricalFillModel,
    Posting,
    QueueFillModel,
    gamma_q,
    queue_probs,
    trade_through_prob,
)
from simp.execution.intraday import IntradayService, ts_at
from simp.runs.engine import Engine
from simp.runs.orchestrator import _fill_summary, output_hash


# --------------------------------------------------------------------------- special functions
def test_gamma_q_closed_forms() -> None:
    for x in (0.1, 1.0, 3.0, 9.0):
        assert gamma_q(1.0, x) == pytest.approx(math.exp(-x), rel=1e-9)
        assert gamma_q(3.0, x) == pytest.approx(math.exp(-x) * (1 + x + x * x / 2), rel=1e-9)
    assert gamma_q(2.0, 0.0) == 1.0
    assert gamma_q(0.0, 1.0) == 0.0
    # series / continued fraction / Wilson-Hilferty agree across their boundaries
    assert gamma_q(199.9, 210.0) == pytest.approx(gamma_q(200.1, 210.0), abs=5e-3)


def test_queue_probs_are_monotone() -> None:
    base = queue_probs(5.0, 100.0, 300.0, 200.0, 60.0, 0.0)
    assert 0 <= base[0] <= base[2] <= base[1] <= 1  # p_full <= E[fraction] <= p_any
    assert queue_probs(5.0, 100.0, 900.0, 200.0, 60.0, 0.0)[0] < base[0]  # more queue ahead
    assert queue_probs(5.0, 100.0, 300.0, 800.0, 60.0, 0.0)[0] < base[0]  # bigger order
    assert queue_probs(5.0, 100.0, 300.0, 200.0, 300.0, 0.0)[0] > base[0]  # longer horizon
    assert queue_probs(5.0, 100.0, 300.0, 200.0, 60.0, 0.3)[0] > base[0]  # trade-through channel
    assert trade_through_prob(0.01, 0.002, 60) > trade_through_prob(0.05, 0.002, 60)
    assert trade_through_prob(0.0, 0.002, 60) == 1.0


def test_ts_at_rolls_into_the_next_hour() -> None:
    d = date(2026, 3, 20)
    assert ts_at(d, 29.999).time().isoformat() == "10:00:00"  # 09:59:59.94 rounds to 10:00:00
    assert ts_at(d, 0.5).time().isoformat() == "09:30:30"


# --------------------------------------------------------------------------- models on data
def _cell(md):  # type: ignore[no-untyped-def]
    """A (session, name) with same-day BMLL fill data and a price."""
    fi = md.fill
    i = md.D - 30
    j = int(np.flatnonzero(fi.day_ok[i] & np.isfinite(md.prc[i]) & md.member[i])[0])
    return i, j


def test_snapshot_carries_fill_inputs(md) -> None:  # type: ignore[no-untyped-def]
    fi = md.fill
    assert fi is not None and fi.fp.shape == (md.D, md.N, 2, 5)
    assert fi.day_ok.sum() > 0 and len(fi.book) > 0  # daily rows and 30-minute buckets
    ok = np.isfinite(fi.fp)
    assert ((fi.fp[ok] >= 0) & (fi.fp[ok] <= 1)).all()
    # deeper levels fill less often
    assert np.nanmean(fi.fp[..., 0]) > np.nanmean(fi.fp[..., 4])


def test_queue_calibration_recovers_known_theta(md) -> None:  # type: ignore[no-untyped-def]
    i, j = _cell(md)
    p = FillModelParams(model="queue", trade_through=False)
    m = QueueFillModel(md, IntradayService(md), p)
    x = m.day_inputs(i, j, 0, 1)
    theta = 0.8
    target = queue_probs(x["lam"], x["s_bar"], theta * x["depth"], x["q_ins"], BMLL_HORIZON_S, 0.0)[0]
    fp = md.fill.fp.copy()
    fp[i, j, 0, 0] = target
    md2 = dataclasses.replace(md, fill=dataclasses.replace(md.fill, fp=fp))
    got, psi, _ = QueueFillModel(md2, IntradayService(md2), p).calibration(i, j, 0, 1)
    assert got == pytest.approx(theta, rel=1e-4)
    assert psi == 1.0


def test_queue_calibration_matches_bmll_at_60s(md) -> None:  # type: ignore[no-untyped-def]
    i, j = _cell(md)
    m = QueueFillModel(md, IntradayService(md), FillModelParams(model="queue"))
    for sk in (0, 1):
        for lv in (1, 3, 5):
            th, psi, flags = m.calibration(i, j, sk, lv)
            x = m.day_inputs(i, j, sk, lv)
            p_tt = trade_through_prob(m.d_px(i, j, lv), m.sigma_px(i, j) * psi, BMLL_HORIZON_S)
            got = queue_probs(x["lam"], x["s_bar"], th * x["depth"], x["q_ins"], BMLL_HORIZON_S, p_tt)[0]
            target = min(max(x["p60"], 1e-4), 1 - 1e-4)
            if "THETA_AT_MIN" not in flags and "THETA_AT_MAX" not in flags:
                assert got == pytest.approx(target, abs=1e-6)
            assert 0 < psi <= 1.0
            assert p_tt <= 0.5 * target + 1e-6 or psi == 1.0


def test_queue_estimate_depends_on_size_horizon_and_level(md) -> None:  # type: ignore[no-untyped-def]
    i, j = _cell(md)
    m = QueueFillModel(md, IntradayService(md), FillModelParams(model="queue"))
    e = m.estimate(Posting(i, j, 1, 200, 3600, 60))
    assert e.source == "QUEUE_CALIBRATED" and 0 < e.p_full < 1
    assert m.estimate(Posting(i, j, 1, 20_000, 3600, 60)).p_full < e.p_full
    assert m.estimate(Posting(i, j, 1, 200, 3600, 600)).p_full > e.p_full
    assert m.estimate(Posting(i, j, 1, 200, 3600, 60, level=3)).p_full < e.p_full


def test_empirical_model_uses_bmll_and_flags_priors(md) -> None:  # type: ignore[no-untyped-def]
    i, j = _cell(md)
    p = FillModelParams(model="bmll_empirical")
    m = EmpiricalFillModel(md, IntradayService(md), p)
    e = m.estimate(Posting(i, j, -1, 300, 7200, 60, level=2))
    assert e.source == "BMLL_FP60" and not e.flags
    assert m.estimate(Posting(i, j, -1, 300, 7200, 300, level=2)).p_full > e.p_full
    none = EmpiricalFillModel(dataclasses.replace(md, fill=None), IntradayService(md), p)
    assert "NO_BMLL_FILL_DATA" in none.estimate(Posting(i, j, -1, 300, 7200, 60)).flags
    # draws are Bernoulli(p_full): the sample mean is close
    rng = np.random.default_rng(1)
    hits = [m.sample(Posting(i, j, -1, 300, 7200, 60, 2), e, rng).filled > 0 for _ in range(4000)]
    assert np.mean(hits) == pytest.approx(e.p_full, abs=0.03)


# --------------------------------------------------------------------------- engine
@pytest.fixture(scope="module")
def queue_run(md, make_cfg):  # type: ignore[no-untyped-def]
    cfg = make_cfg(execution_model="T1", fill={"model": "queue"})
    return cfg, Engine(cfg, md, "01TESTFILLQ").run()


def test_default_config_hash_and_validation() -> None:
    assert "fill" not in RunConfig().canonical_json()  # configs from before fill models keep their hash
    assert '"fill"' in RunConfig(fill=FillModelParams(model="queue")).canonical_json()
    with pytest.raises(ValueError, match="fill models apply"):
        RunConfig(execution_model="T0", fill=FillModelParams(model="queue"))


def test_t1_fill_model_orders_complete_and_postings_are_recorded(queue_run) -> None:  # type: ignore[no-untyped-def]
    _, out = queue_run
    posted = [c for c in out.children if c.fill_estimate and c.fill_estimate.get("postings")]
    cleanup = [c for c in out.children if c.fill_estimate and c.fill_estimate.get("cleanup_of")]
    assert posted and cleanup, "some passive postings missed and were cleaned up"
    ids = {c.child_order_id for c in posted}
    assert all(c.fill_estimate["cleanup_of"] in ids for c in cleanup)
    assert {c.status for c in posted} >= {"FILLED"} and {c.status for c in posted} & {"CANCELLED", "PARTIAL"}
    cont = [t for t in out.trader_orders if t.strategy.startswith("ALGO") or t.strategy == "HIGH_TOUCH"]
    assert cont and all(t.status == "FILLED" for t in cont)  # unfilled: cross -> T1 orders complete
    for c in posted:
        fe = c.fill_estimate
        assert 0 <= fe["p_full"] <= 1 and fe["model"].startswith("queue@")


def test_fill_model_run_is_deterministic(md, make_cfg, queue_run) -> None:  # type: ignore[no-untyped-def]
    cfg, out = queue_run
    assert output_hash(Engine(cfg, md, "01TESTFILLQ").run()) == output_hash(out)


def test_unfilled_expire_leaves_quantity_unfilled(md, make_cfg) -> None:  # type: ignore[no-untyped-def]
    out = Engine(
        make_cfg(execution_model="T1", fill={"model": "queue", "unfilled": "expire"}), md, "01EXP"
    ).run()
    exp = [t for t in out.trader_orders if t.status == "EXPIRED" and t.params.get("unfilled")]
    assert exp, "missed passive quantity expires instead of crossing"
    assert not [c for c in out.children if c.fill_estimate and c.fill_estimate.get("cleanup_of")]


def test_t2_fill_model_posts_passively_and_catches_up(md, make_cfg) -> None:  # type: ignore[no-untyped-def]
    out = Engine(make_cfg(execution_model="T2", fill={"model": "bmll_empirical"}), md, "01T2F").run()
    t2 = [f for f in out.fills if f.fill_model == "T2_REPLAY"]
    assert {"ADD", "REMOVE"} <= {f.liquidity for f in t2}
    for f in t2[:500]:
        assert f.quantity <= f.ref_snapshot["cap"] + 1e-9  # the interval cap still binds
    posts = [p for c in out.children if c.fill_estimate for p in c.fill_estimate.get("postings", [])]
    assert posts and any(p[4] < p[1] for p in posts)


def test_loc_respects_its_limit(md) -> None:  # type: ignore[no-untyped-def]
    from simp.accounting.calendar import ny_ts
    from simp.config.run_config import CostModelParams
    from simp.domain.ids import IdFactory
    from simp.domain.records import TraderOrder
    from simp.execution.models import Executor

    i, j = _cell(md)
    ex = Executor(md, IntradayService(md), "T1", CostModelParams(), IdFactory("01LOC"), "01LOC", 1)  # type: ignore[arg-type]
    day = md.sessions[i]
    p_auc = float(md.auc_price[i, j]) if math.isfinite(float(md.auc_price[i, j])) else float(md.prc[i, j])

    def loc(limit: float, tid: str) -> TraderOrder:
        return TraderOrder(
            tid,
            "PM" + tid,
            "01LOC",
            "DESK",
            "LOC",
            None,
            "BRK_B",
            100.0,
            ny_ts(day, time(15, 40)),
            ny_ts(day, time(16, 0)),
            p_auc,
            {"limit": limit},
            "NEW",
            1.0,
            int(md.permnos[j]),
            "BUY",
        )

    below, above = (
        loc(p_auc * 0.98, "T1LOCBELOW0000000000000000"),
        loc(p_auc * 1.02, "T1LOCABOVE0000000000000000"),
    )
    res = ex.execute(i, [below, above])
    assert below.status == "EXPIRED" and above.status == "FILLED"
    assert {f.trader_order_id for f in res.fills} == {above.trader_order_id}


# --------------------------------------------------------------------------- TCA and report
def test_fill_tca_columns_and_report(md, queue_run) -> None:  # type: ignore[no-untyped-def]
    cfg, out = queue_run
    rows, _ = build_tca(out, md, cfg.cost, str(cfg.timing.rule))
    with_fill = [r for r in rows if r["fill_model"]]
    assert with_fill
    for r in with_fill:
        if r["passive_posted_qty"]:
            assert 0 <= r["passive_fill_rate"] <= 1 and 0 <= r["pred_fill_rate"] <= 1
    rep = _fill_summary(cfg, out, rows)
    assert rep["available"] and rep["total"]["postings"] > 0
    assert sum(b["n"] for b in rep["calibration"]) == rep["total"]["postings"]
    assert rep["by_half_hour"] and rep["costs"]["orders"] == len(with_fill)
    no = fill_report(posting_rows([], {}, {}), [], "always")
    assert no["available"] is False


def test_sample_plan_strata_and_days(md, snapshot) -> None:  # type: ignore[no-untyped-def]
    from simp.data.fill_sample import sample_plan
    from simp.data.lake.store import Lake

    smap = Lake().read(snapshot, "derived", "security_map")
    plan = sample_plan(md, smap, date(2025, 9, 1), date(2026, 3, 27), 8, 4)
    assert plan.height > 0 and plan["date"].n_unique() <= 4
    assert set(plan["day_kind"]) & {"rebalance"}
    assert {"ticker", "mic", "date"} <= set(plan.columns)


def test_fill_daily_reads_percentages(md) -> None:  # type: ignore[no-untyped-def]
    from simp.data.derived import _percent_to_unit

    df = pl.DataFrame({"fp_bid1": [20.0, 40.0, 95.0], "x": [1.0, 2.0, 3.0]})
    out = _percent_to_unit(df, ["fp_bid1"])
    assert out["fp_bid1"].to_list() == pytest.approx([0.2, 0.4, 0.95])
    assert _percent_to_unit(out, ["fp_bid1"])["fp_bid1"].to_list() == pytest.approx([0.2, 0.4, 0.95])
