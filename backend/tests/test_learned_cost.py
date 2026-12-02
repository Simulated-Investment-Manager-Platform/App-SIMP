"""A learned pre-trade cost model as the charged cost (RunConfig.cost.model = "learned"; docs/tca-regression.md):
T1 charges its prediction as the order's cost; T2 (hybrid) charges crossing slices its cost beyond the half-spread
on top of the real minute prices."""

from __future__ import annotations

import math
import types
from datetime import time

import joblib
import numpy as np
import pytest
from sklearn.dummy import DummyRegressor

from simp.accounting.calendar import ny_ts
from simp.analytics import tca_models as tm
from simp.config.run_config import CostModelParams, RunConfig
from simp.data.lake.store import Lake
from simp.data.stc_features import DAILY_FEATURES
from simp.domain.ids import IdFactory
from simp.domain.records import TraderOrder
from simp.errors import DataMissingError
from simp.execution.intraday import IntradayService
from simp.execution.learned_cost import FALLBACK_FLAG
from simp.execution.models import Executor
from simp.runs.orchestrator import _cost_model_summary, resolve_cost_model

CONST = 12.0


@pytest.fixture(scope="module")
def toy_sha(tmp_path_factory, snapshot: str) -> str:  # type: ignore[no-untyped-def]
    """A model on daily inputs that predicts 12 bps for every order, registered in the test lake."""
    feats = list(DAILY_FEATURES)
    est = DummyRegressor(strategy="constant", constant=CONST).fit(np.zeros((2, len(feats))), [CONST, CONST])
    d = tmp_path_factory.mktemp("models")
    joblib.dump(
        tm.TcaModel("toy_const12", "sklearn", feats, estimator=est, meta={"role": "estimate"}), d / "t.joblib"
    )
    (sha,) = tm.register(d, Lake().root)
    return sha


def _cell(md, back: int = 30):  # type: ignore[no-untyped-def]
    i = md.D - back
    ok = np.isfinite(md.prc[i]) & md.member[i] & (np.nan_to_num(md.adv20[i]) > 0)
    return i, int(np.flatnonzero(ok)[0])


def _order(md, i: int, j: int, strategy: str, qty: float, tid: str) -> TraderOrder:  # type: ignore[no-untyped-def]
    day = md.sessions[i]
    win = (time(9, 30), time(15, 50)) if strategy != "MOC" else (time(15, 45), time(16, 0))
    return TraderOrder(
        (tid + strategy).ljust(26, "0")[:26],
        ("PM" + tid + strategy).ljust(26, "0")[:26],
        "01LRN",
        "DESK",
        strategy,
        None,
        "BRK_A",
        float(qty),
        ny_ts(day, win[0]),
        ny_ts(day, win[1]),
        float(md.prc[i, j]),
        {},
        "NEW",
        1.0,
        int(md.permnos[j]),
        "BUY",
    )


def _ex(md, snapshot: str, cost: CostModelParams, model: str = "T1") -> Executor:  # type: ignore[no-untyped-def]
    return Executor(md, IntradayService(md), model, cost, IdFactory("01LRN"), "01LRN", 1, snapshot=snapshot)  # type: ignore[arg-type]


def _learned(sha: str, add: bool = False) -> CostModelParams:
    return CostModelParams(model="learned", learned="toy_const12", learned_sha=sha, learned_add_t1_impact=add)


def test_default_configs_keep_their_hash_and_learned_needs_t1_or_t2() -> None:
    base = RunConfig()
    assert '"learned' not in base.canonical_json() and '"model":"formula"' not in base.canonical_json()
    learned = RunConfig(cost=CostModelParams(model="learned", learned_sha="x"))
    assert learned.config_hash() != base.config_hash()
    with pytest.raises(ValueError, match="charged by T1"):
        RunConfig(execution_model="T0", cost=CostModelParams(model="learned"))
    assert (
        RunConfig(execution_model="T2", cost=CostModelParams(model="learned", learned_sha="x")).cost.model
        == "learned"
    )


def test_continuous_orders_are_charged_the_models_cost(md, snapshot: str, toy_sha: str) -> None:  # type: ignore[no-untyped-def]
    i, j = _cell(md)
    q = math.floor(0.01 * float(md.adv20[i, j]))
    vw, moc = _order(md, i, j, "ALGO_VWAP", q, "V"), _order(md, i, j, "MOC", q, "M")
    res = _ex(md, snapshot, _learned(toy_sha)).execute(i, [vw, moc])
    f_vw = [f for f in res.fills if f.trader_order_id == vw.trader_order_id]
    f_moc = [f for f in res.fills if f.trader_order_id == moc.trader_order_id]
    assert f_vw and all(f.ref_snapshot["learned_bps"] == CONST for f in f_vw)
    assert all(f.ref_snapshot["cost_model"] == "toy_const12" for f in f_vw)
    assert all(f.ref_snapshot["impact_bps"] == pytest.approx(CONST) for f in f_vw)  # VWAP: no schedule factor
    # the fill price is the mid moved by the model's cost
    for f in f_vw:
        assert f.price == pytest.approx(f.ref_snapshot["mid"] * (1 + CONST / 1e4), abs=0.011)
    assert all("cost_model" not in f.ref_snapshot for f in f_moc)  # auctions keep their own model
    # the formula charges something else for the same order
    vw2 = _order(md, i, j, "ALGO_VWAP", q, "V")
    res2 = _ex(md, snapshot, CostModelParams()).execute(i, [vw2])
    assert res2.fills[0].ref_snapshot["impact_bps"] != pytest.approx(CONST)


def test_t1_impact_can_be_added_on_top(md, snapshot: str, toy_sha: str) -> None:  # type: ignore[no-untyped-def]
    from simp.execution.impact import participation_impact_bps

    i, j = _cell(md)
    q = math.floor(0.05 * float(md.adv20[i, j]))
    ex = _ex(md, snapshot, _learned(toy_sha, add=True))
    vw = _order(md, i, j, "ALGO_VWAP", q, "A")
    f = ex.execute(i, [vw]).fills[0]
    want = CONST + participation_impact_bps(q, ex._adv(i, j), ex._sigma(i, j), ex.cost)
    assert f.ref_snapshot["impact_bps"] == pytest.approx(want, rel=1e-3)


def test_orders_the_model_cannot_price_fall_back_flagged(md, snapshot: str, toy_sha: str) -> None:  # type: ignore[no-untyped-def]
    i = 3  # the lake's fourth session: no 15 sessions of volume yet, so no ADV30 to size the order on
    j = int(np.flatnonzero(np.isfinite(md.prc[i]))[0])
    vw = _order(md, i, j, "ALGO_VWAP", 100.0, "F")
    ex = _ex(md, snapshot, _learned(toy_sha))
    fills = ex.execute(i, [vw]).fills
    assert fills and all(FALLBACK_FLAG in f.ref_snapshot["flags"] for f in fills)
    assert all("learned_bps" not in f.ref_snapshot for f in fills)
    assert ex.learned is not None and vw.trader_order_id in ex.learned.fallback


def test_the_run_summary_counts_priced_and_fallback_orders(toy_sha: str) -> None:
    cfg = RunConfig(cost=_learned(toy_sha))
    fill = lambda tid, ref: types.SimpleNamespace(trader_order_id=tid, ref_snapshot=ref)  # noqa: E731
    out = types.SimpleNamespace(
        fills=[
            fill("a", {"learned_bps": 12.0}),
            fill("a", {"learned_bps": 12.0}),
            fill("b", {"flags": [FALLBACK_FLAG]}),
            fill("c", {}),
        ]
    )
    s = _cost_model_summary(cfg, out)  # type: ignore[arg-type]
    assert s["priced_orders"] == 1 and s["fallback_orders"] == 1 and s["fallback_share"] == pytest.approx(0.5)
    assert _cost_model_summary(RunConfig(), out) == {"model": "formula"}  # type: ignore[arg-type]


def test_submit_pins_the_model(toy_sha: str) -> None:
    cfg = resolve_cost_model(RunConfig(cost=CostModelParams(model="learned", learned="toy_const12")))
    assert cfg.cost.learned_sha == toy_sha
    with pytest.raises(DataMissingError, match="no cost model named"):
        resolve_cost_model(RunConfig(cost=CostModelParams(model="learned", learned="nope")))
    with pytest.raises(DataMissingError, match="SIMP's own formula"):
        resolve_cost_model(RunConfig(cost=CostModelParams(model="learned", learned="simp_t1")))
    assert resolve_cost_model(RunConfig()) == RunConfig()


# --------------------------------------------------------------------------- T2 hybrid
def _t2_cell(md):  # type: ignore[no-untyped-def]
    """A name whose half-spread is under the toy model's 12 bps, so the model charges depth beyond the touch."""
    i = md.D - 30
    ok = np.isfinite(md.prc[i]) & md.member[i] & (np.nan_to_num(md.adv20[i]) > 0)
    ok &= np.nan_to_num(md.spread_bps[i], nan=1e9) < 2 * CONST - 4
    return i, int(np.flatnonzero(ok)[0])


def _pair(md, snapshot: str, toy_sha: str, tid: str, add: bool = False):  # type: ignore[no-untyped-def]
    i, j = _t2_cell(md)
    q = math.floor(0.2 * float(md.adv20[i, j]))  # big enough to fall behind the 10% minute cap and cross
    plain = (
        _ex(md, snapshot, CostModelParams(), "T2").execute(i, [_order(md, i, j, "ALGO_VWAP", q, tid)]).fills
    )
    ex = _ex(md, snapshot, _learned(toy_sha, add), "T2")
    hyb = ex.execute(i, [_order(md, i, j, "ALGO_VWAP", q, tid)]).fills
    return i, j, ex, plain, hyb


def test_t2_hybrid_charges_crossing_slices_the_depth_beyond_the_touch(
    md, snapshot: str, toy_sha: str
) -> None:  # type: ignore[no-untyped-def]
    i, j, _, plain, hyb = _pair(md, snapshot, toy_sha, "H")
    assert len(plain) == len(hyb) and plain
    depth = max(CONST - 0.5 * float(md.spread_bps[i, j]), 0.0)
    assert depth > 0
    crossed = 0
    for a, b in zip(plain, hyb, strict=True):
        assert (a.quantity, a.liquidity, a.exec_ts) == (b.quantity, b.liquidity, b.exec_ts)  # same replay
        r = b.ref_snapshot
        assert r["cost_model"] == "toy_const12" and r["learned_bps"] == CONST
        assert r["learned_depth_bps"] == pytest.approx(depth, abs=1e-3)
        if b.liquidity == "REMOVE":
            crossed += 1
            assert b.price - a.price == pytest.approx(
                r["mid"] * depth / 1e4, abs=0.0101
            )  # BUY: pays more (cents)
        else:  # passive and dark slices keep the replay's price
            assert b.price == a.price
    assert crossed > 0


def test_t2_hybrid_can_add_t1_impact_to_every_slice(md, snapshot: str, toy_sha: str) -> None:  # type: ignore[no-untyped-def]
    from simp.execution.impact import participation_impact_bps

    i, j, ex, plain, hyb = _pair(md, snapshot, toy_sha, "I", add=True)
    q = math.floor(0.2 * float(md.adv20[i, j]))
    t1 = participation_impact_bps(q, ex._adv(i, j), ex._sigma(i, j), ex.cost)
    assert t1 > 0
    depth = hyb[0].ref_snapshot["learned_depth_bps"]
    for a, b in zip(plain, hyb, strict=True):
        want = t1 + (depth if b.liquidity == "REMOVE" else 0.0)
        assert b.price - a.price == pytest.approx(b.ref_snapshot["mid"] * want / 1e4, abs=0.0101)


def test_t2_orders_the_model_cannot_price_stay_plain_replay(md, snapshot: str, toy_sha: str) -> None:  # type: ignore[no-untyped-def]
    i = 3  # no ADV30 yet
    j = int(np.flatnonzero(np.isfinite(md.prc[i]))[0])
    plain = (
        _ex(md, snapshot, CostModelParams(), "T2")
        .execute(i, [_order(md, i, j, "ALGO_VWAP", 100.0, "G")])
        .fills
    )
    hyb = (
        _ex(md, snapshot, _learned(toy_sha), "T2")
        .execute(i, [_order(md, i, j, "ALGO_VWAP", 100.0, "G")])
        .fills
    )
    assert hyb and [f.price for f in hyb] == [f.price for f in plain]
    assert all(FALLBACK_FLAG in f.ref_snapshot["flags"] and "learned_bps" not in f.ref_snapshot for f in hyb)


def test_t2_summary_says_how_the_cost_was_charged(toy_sha: str) -> None:
    out = types.SimpleNamespace(
        fills=[types.SimpleNamespace(trader_order_id="a", ref_snapshot={"learned_bps": 1.0})]
    )
    s = _cost_model_summary(RunConfig(execution_model="T2", cost=_learned(toy_sha)), out)  # type: ignore[arg-type]
    assert s["charged_as"] == "depth beyond the touch" and s["priced_orders"] == 1
    assert _cost_model_summary(RunConfig(cost=_learned(toy_sha)), out)["charged_as"] == "order cost"  # type: ignore[arg-type]
