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
    STAY_UPLIFT,
    EmpiricalFillModel,
    Posting,
    QueueFillModel,
    gamma_q,
    queue_probs,
    stay_p60,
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
    fp[i, j, 0, 0] = target / STAY_UPLIFT[0]  # BMLL publishes the naive rate; the model converts it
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
    assert e.source == "BMLL_FP60" and e.flags == ("FP_NAIVE_UPLIFT",)
    # BMLL's naive rate is converted to the rate for an order that stays; "stays" turns that off
    raw = float(md.fill.fp[i, j, 1, 1])
    kept = EmpiricalFillModel(
        md, IntradayService(md), FillModelParams(model="bmll_empirical", fp_definition="stays")
    )
    e_st = kept.estimate(Posting(i, j, -1, 300, 7200, 60, level=2))
    assert not e_st.flags and e.p_full > e_st.p_full
    assert stay_p60(raw, 2, "naive")[0] == pytest.approx(min(raw * STAY_UPLIFT[1], 0.98))
    assert stay_p60(0.5, 1, "naive")[0] == 0.98 and stay_p60(0.5, 1, "stays")[0] == 0.5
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


# --------------------------------------------------------------------------- Phase 3: Lab-trained surface
def _toy_surface(tmp_path):  # type: ignore[no-untyped-def]
    import itertools
    import json as _json
    import zipfile

    grid = dict(
        side=["BID", "ASK"],
        level=[1, 2, 3, 4, 5],
        size0=[100, 1000],
        queue_ahead=[0, 1000, 10000],
        spread_ticks=[1, 5],
        exec_same_60s=[100, 10000],
        half_hour=list(range(13)),
        price=[20, 400],
    )
    rows = []
    for v in itertools.product(*grid.values()):
        r = dict(zip(grid, v, strict=True))
        base = 0.8 / r["level"] / (1 + r["queue_ahead"] / 1000) * (1 + 0.5 * (r["exec_same_60s"] > 1000))
        for t, mult in ((1, 0.2), (10, 0.5), (60, 0.8), (300, 1.0)):
            r[f"p_full_{t}s"] = min(base * mult, 0.97)
            r[f"p_any_{t}s"] = min(base * mult * 1.2, 0.99)
        rows.append(r)
    pq_path = tmp_path / "fill_surface_v1.parquet"
    pl.DataFrame(rows).write_parquet(pq_path)
    zp = tmp_path / "simp_fill_model.zip"
    with zipfile.ZipFile(zp, "w") as z:
        z.write(pq_path, "fill_surface_v1.parquet")
        z.writestr("model_card.json", _json.dumps({"name": "toy"}))
    return zp, rows


def test_surface_registry_and_lookup(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from simp.data.fill_surface import FillSurface, latest, p_by, register, registered, time_of

    zp, rows = _toy_surface(tmp_path)
    root = tmp_path / "lake"
    sha = register(zp, root)
    assert latest(root) == sha and register(zp, root) == sha  # content-addressed
    assert registered(root)[-1]["model_card"]["name"] == "toy"
    s = FillSurface.load(sha, root)
    r = next(
        x
        for x in rows
        if x["side"] == "BID"
        and x["level"] == 2
        and x["queue_ahead"] == 1000
        and x["size0"] == 100
        and x["spread_ticks"] == 1
        and x["exec_same_60s"] == 100
        and x["half_hour"] == 3
        and x["price"] == 20
    )
    out, flags = s.lookup({k: r[k] for k in s.inputs})
    assert out["p_full_60s"] == pytest.approx(r["p_full_60s"]) and not flags
    mid, _ = s.lookup({**{k: r[k] for k in s.inputs}, "queue_ahead": 300})  # between 0 and 1000 (log1p axis)
    lo = s.lookup({**{k: r[k] for k in s.inputs}, "queue_ahead": 0})[0]["p_full_60s"]
    assert r["p_full_60s"] < mid["p_full_60s"] < lo
    _, fl = s.lookup({**{k: r[k] for k in s.inputs}, "queue_ahead": 1e6, "level": 7})
    assert "SURFACE_QUEUE_AHEAD_CLAMPED" in fl and "SURFACE_LEVEL_NEAREST" in fl
    for t in (1, 10, 60, 300):
        assert p_by(out, "full", t) == pytest.approx(out[f"p_full_{t}s"], abs=1e-9)
    assert p_by(out, "full", 30) < p_by(out, "full", 60) < p_by(out, "full", 600)
    u = p_by(out, "full", 42.0)
    assert time_of(out, "full", u, 300) == pytest.approx(42.0, abs=1e-3)


def test_surface_model_run_and_pinning(md, make_cfg, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from simp.data.fill_surface import register
    from simp.data.lake.store import Lake
    from simp.errors import DataMissingError
    from simp.runs.orchestrator import resolve_fill_surface

    root = tmp_path / "lake2"
    monkeypatch.setattr(Lake, "__init__", lambda self, root_=None: setattr(self, "root", root))
    cfg = make_cfg(execution_model="T1", fill={"model": "surface"})
    with pytest.raises(DataMissingError, match="no fill surface"):
        resolve_fill_surface(cfg)
    sha = register(_toy_surface(tmp_path)[0], root)
    pinned = resolve_fill_surface(cfg)
    assert pinned.fill.surface == sha and pinned.config_hash() != cfg.config_hash()
    out = Engine(pinned, md, "01TESTSURF").run()
    posted = [c for c in out.children if c.fill_estimate and c.fill_estimate.get("postings")]
    assert posted and {c.fill_estimate["model"] for c in posted} == {f"surface@{sha[:12]}"}
    lit = [c for c in posted if not c.fill_estimate.get("dark")]
    assert lit and {c.fill_estimate["source"] for c in lit} == {"SURFACE"}
    assert all(0 <= c.fill_estimate["p_full"] <= 1 for c in posted)


def test_validation_registry(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import zipfile

    from simp.data.fill_surface import latest_validation, register_validation

    zp = tmp_path / "simp_fill_validation.zip"
    with zipfile.ZipFile(zp, "w") as z:
        z.writestr(
            "summary.csv",
            "predictor,tau_s,probes,simulated_rate,predicted_mean,bias,ece,brier\n"
            "phase1,60,100,0.30,0.32,0.02,0.03,0.2\nkm,60,100,0.30,0.40,0.10,0.10,0.25\n",
        )
        z.writestr("calibration.csv", "predictor,tau_s,bin,n,predicted,simulated\nphase1,60,a,50,0.2,0.25\n")
        z.writestr(
            "validation_summary.json", '{"verdict": {"best_60s": "phase1"}, "probes": 100, "ticker_days": 2}'
        )
    root = tmp_path / "lake"
    assert latest_validation(root) is None
    sha = register_validation(zp, root)
    v = latest_validation(root)
    assert v is not None and v["sha256"] == sha and len(v["summary"]) == 2
    assert v["verdict"]["verdict"]["best_60s"] == "phase1" and v["calibration"][0]["simulated"] == 0.25
