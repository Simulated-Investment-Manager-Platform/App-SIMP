"""TWAP, POV, LOC (relative limits) and the broker risk bid."""

from __future__ import annotations

import math
from datetime import time

import numpy as np
import pytest

from simp.accounting.calendar import ny_ts
from simp.config.run_config import CostModelParams
from simp.desk.policy import load_policy
from simp.domain.ids import IdFactory
from simp.domain.records import TraderOrder
from simp.execution.intraday import IntradayService, minutes_from_open
from simp.execution.models import Executor
from simp.execution.risk_bid import BidName, RiskBidParams, quote_program
from simp.runs.engine import Engine

POLICY_HEAD = """
name: t
version: 1
desk_id: DESK_US_EQ
expected_auction: {window: 20, statistic: median, event_date_multiple: prior}
rules:
"""


def _policy(rule: str) -> str:
    return POLICY_HEAD + rule + "\n  - {name: fallback, when: {}, then: [{strategy: MOC, broker: BRK_B}]}\n"


# --------------------------------------------------------------------------- policy checks
def test_bundled_policies_load() -> None:
    for name in ("default", "algo_menu", "risk_bid"):
        load_policy(name)


@pytest.mark.parametrize(
    ("leg", "match"),
    [
        ("{strategy: LOC, broker: BRK_B}", "LOC needs limit_bps"),
        ("{strategy: LOC, broker: BRK_B, params: {limit_bps: 10, limit_ref: vwap}}", "limit_ref"),
        ("{strategy: ALGO_POV, broker: BRK_A, params: {pov_rate: 0.9}}", "pov_rate"),
        ("{strategy: RISK_BID, broker: BRK_C, params: {base: 2}}", "unknown RISK_BID params"),
        ("{strategy: RISK_BID, broker: BRK_C, params: {rho: 2}}", "rho"),
    ],
)
def test_policy_rejects_bad_strategy_params(leg: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        load_policy(_policy(f"  - {{name: r, when: {{instruction: TARGET_CLOSE}}, then: [{leg}]}}"))


# --------------------------------------------------------------------------- risk bid pricing
def _name(key: str, side: int, pct_adv: float, sigma: float = 0.02) -> BidName:
    return BidName(key, side, 1e6 * pct_adv, 50.0, 1e6, sigma)


def test_risk_bid_prices_liquidity_risk_and_balance() -> None:
    p, cost = RiskBidParams(), CostModelParams()
    small = quote_program([_name("a", 1, 0.01)], p, cost)
    big = quote_program([_name("a", 1, 0.20)], p, cost)
    assert p.base_bps < small.premium_bps < big.premium_bps  # more of ADV: longer unwind, more impact
    one_sided = quote_program([_name(str(k), 1, 0.05) for k in range(20)], p, cost)
    balanced = quote_program([_name(str(k), 1 if k % 2 else -1, 0.05) for k in range(20)], p, cost)
    assert balanced.risk_bps < one_sided.risk_bps  # sells hedge buys
    assert balanced.impact_bps == pytest.approx(one_sided.impact_bps)
    hedged = quote_program([_name(str(k), 1, 0.05) for k in range(20)], RiskBidParams(rho=0.0), cost)
    assert hedged.risk_bps < one_sided.risk_bps
    capped = quote_program([_name("a", 1, 5.0)], RiskBidParams(max_bps=40.0), cost)
    assert capped.premium_bps == 40.0
    q = balanced.as_json()
    assert q["n_names"] == 20 and 0 < q["diversification"] < 1


# --------------------------------------------------------------------------- executor
def _cell(md):  # type: ignore[no-untyped-def]
    i = md.D - 30
    ok = np.isfinite(md.prc[i]) & md.member[i] & (np.nan_to_num(md.adv20[i]) > 0)
    return i, int(np.flatnonzero(ok)[0])


def _order(md, i: int, j: int, strategy: str, qty: float, window, params=None, tid="T") -> TraderOrder:  # type: ignore[no-untyped-def]
    day = md.sessions[i]
    return TraderOrder(
        (tid + strategy).ljust(26, "0")[:26],
        ("PM" + tid + strategy).ljust(26, "0")[:26],
        "01STRAT",
        "DESK",
        strategy,
        None,
        "BRK_A",
        float(qty),
        ny_ts(day, window[0]),
        ny_ts(day, window[1]),
        float(md.prc[i, j]),
        params or {},
        "NEW",
        1.0,
        int(md.permnos[j]),
        "BUY",
    )


def _ex(md, model: str = "T1") -> Executor:  # type: ignore[no-untyped-def]
    return Executor(md, IntradayService(md), model, CostModelParams(), IdFactory("01STRAT"), "01STRAT", 1)  # type: ignore[arg-type]


def test_twap_is_even_in_time_and_pays_more_impact_than_vwap(md) -> None:  # type: ignore[no-untyped-def]
    i, j = _cell(md)
    q = math.floor(0.02 * float(md.adv20[i, j]))
    win = (time(9, 30), time(15, 50))
    tw, vw = _order(md, i, j, "ALGO_TWAP", q, win, tid="TW"), _order(md, i, j, "ALGO_VWAP", q, win, tid="VW")
    res = _ex(md).execute(i, [tw, vw])
    assert tw.status == vw.status == "FILLED"
    t_min = sorted(
        minutes_from_open(f.exec_ts.astimezone(ny_ts(md.sessions[i], time(10)).tzinfo).time())
        for f in res.fills
        if f.trader_order_id == tw.trader_order_id
    )
    gaps = np.diff(t_min)
    assert gaps.max() - gaps.min() <= 1.01  # evenly spaced (to the minute rounding of fills)
    tw_f = [f for f in res.fills if f.trader_order_id == tw.trader_order_id]
    vw_f = [f for f in res.fills if f.trader_order_id == vw.trader_order_id]
    facs = [f.ref_snapshot["twap_factor"] for f in tw_f]
    assert min(facs) < 1 < max(facs)  # cheaper at the open and close, dearer midday
    imp = lambda fs: sum(f.ref_snapshot["impact_bps"] * f.quantity for f in fs) / sum(f.quantity for f in fs)  # noqa: E731
    assert imp(tw_f) > imp(vw_f)
    assert all("twap_factor" not in f.ref_snapshot for f in vw_f)


def test_pov_finishes_early_or_leaves_the_rest_unfilled(md) -> None:  # type: ignore[no-untyped-def]
    i, j = _cell(md)
    ex = _ex(md)
    cont = ex._continuous_volume(i, j)
    win = (time(9, 30), time(15, 50))
    small = _order(md, i, j, "ALGO_POV", math.floor(0.01 * cont), win, {"pov_rate": 0.10}, tid="PS")
    big = _order(md, i, j, "ALGO_POV", math.floor(0.30 * cont), win, {"pov_rate": 0.10}, tid="PB")
    res = ex.execute(i, [small, big])
    assert small.status == "FILLED"
    last = max(f.exec_ts for f in res.fills if f.trader_order_id == small.trader_order_id)
    assert last < ny_ts(md.sessions[i], time(11, 0))  # 1% of the day at 10% of volume: done early
    assert big.status == "EXPIRED" and big.params["unfilled"] > 0
    got = sum(f.quantity for f in res.fills if f.trader_order_id == big.trader_order_id)
    curve = IntradayService(md).minute_curve()
    assert got == pytest.approx(0.10 * cont * curve[: int(minutes_from_open(win[1]))].sum(), rel=0.01)
    assert {f.ref_snapshot["pov_rate"] for f in res.fills if f.trader_order_id == big.trader_order_id} == {
        0.10
    }


def test_t2_pov_respects_its_rate_each_minute(md) -> None:  # type: ignore[no-untyped-def]
    i, j = _cell(md)
    o = _order(
        md,
        i,
        j,
        "ALGO_POV",
        math.floor(0.3 * float(md.adv20[i, j])),
        (time(9, 30), time(15, 50)),
        {"pov_rate": 0.05},
        tid="P2",
    )
    res = _ex(md, "T2").execute(i, [o])
    assert res.fills
    for f in res.fills:
        assert f.quantity <= 0.05 * f.ref_snapshot["interval_volume"] + 1e-9
        assert f.ref_snapshot["pov_rate"] == 0.05


# --------------------------------------------------------------------------- engine runs
@pytest.fixture(scope="module")
def menu_run(md, make_cfg):  # type: ignore[no-untyped-def]
    cfg = make_cfg(execution_model="T1", desk_policy="algo_menu")
    return Engine(cfg, md, "01TESTMENU").run()


@pytest.fixture(scope="module")
def bid_run(md, make_cfg):  # type: ignore[no-untyped-def]
    cfg = make_cfg(execution_model="T1", desk_policy="risk_bid")
    return Engine(cfg, md, "01TESTRBID").run()


def test_loc_policy_limits_are_relative_and_respected(menu_run) -> None:  # type: ignore[no-untyped-def]
    locs = [t for t in menu_run.trader_orders if t.strategy == "LOC"]
    assert locs
    fills: dict[str, list] = {}
    for f in menu_run.fills:
        fills.setdefault(f.trader_order_id, []).append(f)
    for t in locs:
        s = 1 if t.side == "BUY" else -1
        assert t.params["limit"] == pytest.approx(t.arrival_price * (1 + s * 100 / 1e4), abs=0.006)
        for f in fills.get(t.trader_order_id, []):
            assert s * (f.price - t.params["limit"]) <= 0.005
        if t.status == "EXPIRED":
            assert t.trader_order_id not in fills
    assert any(t.strategy == "ALGO_POV" for t in menu_run.trader_orders)


def test_risk_bid_run_fills_at_close_and_charges_the_quote(md, bid_run) -> None:  # type: ignore[no-untyped-def]
    bids = [t for t in bid_run.trader_orders if t.strategy == "RISK_BID"]
    assert bids
    progs = {p.program_id: p for p in bid_run.programs}
    by_to = {t.trader_order_id: t for t in bids}
    fills = [f for f in bid_run.fills if f.trader_order_id in by_to]
    assert fills and {f.venue_mic for f in fills} == {"OTC"} and {f.liquidity for f in fills} == {"CROSS"}
    for f in fills:
        t = by_to[f.trader_order_id]
        i = md.cal.index(f.exec_ts.astimezone(ny_ts(md.sessions[0], time(10)).tzinfo).date())
        assert f.price == pytest.approx(float(md.prc[i, md.j(f.permno)]), abs=0.006)
        assert f.fees_usd == 0.0
        assert f.commission_usd == pytest.approx(t.commission_bps * f.price * f.quantity / 1e4, abs=0.01)
        assert t.commission_bps == pytest.approx(t.params["risk_bid"]["premium_bps"], abs=1e-3)
        assert t.program_id in progs and progs[t.program_id].fee_bps == pytest.approx(
            t.commission_bps, abs=1e-3
        )
    assert all(t.status == "FILLED" for t in bids)


# --------------------------------------------------------------------------- broker quality
def test_uniform_brokers_keep_old_configs() -> None:
    from simp.config.run_config import RunConfig

    assert "broker_quality" not in RunConfig().canonical_json()
    assert '"broker_quality":"profiles"' in RunConfig(broker_quality="profiles").canonical_json()


def _ex_q(md, model: str = "T1", profiles: bool = True) -> Executor:  # type: ignore[no-untyped-def]
    return Executor(
        md,
        IntradayService(md),
        model,
        CostModelParams(),
        IdFactory("01BQ"),
        "01BQ",
        1,
        broker_quality=profiles,  # type: ignore[arg-type]
    )


def test_broker_profiles_scale_impact_by_size(md) -> None:  # type: ignore[no-untyped-def]
    from simp.desk.reference import BROKER_QUALITY

    i, j = _cell(md)
    adv = float(md.adv20[i, j])
    win = (time(9, 30), time(15, 50))

    def impact(broker: str, qty: float, profiles: bool) -> float:
        o = _order(md, i, j, "ALGO_VWAP", qty, win, tid="Q" + broker[-1] + str(int(profiles)) + str(int(qty)))
        o.broker_id = broker
        f = _ex_q(md, profiles=profiles).execute(i, [o]).fills[0]
        return float(f.ref_snapshot["impact_bps"])

    small, large = math.floor(0.002 * adv), math.floor(0.05 * adv)
    base_s, base_l = impact("BRK_A", small, False), impact("BRK_A", large, False)
    for b in ("BRK_A", "BRK_D", "BRK_E"):
        q = BROKER_QUALITY[b]
        assert impact(b, small, True) == pytest.approx(base_s * q.impact_small, rel=1e-3)
        assert impact(b, large, True) == pytest.approx(base_l * q.impact_large, rel=1e-3)
    assert impact("BRK_D", large, True) < impact("BRK_A", large, True)  # high touch wins on blocks
    assert impact("BRK_A", small, True) < impact("BRK_D", small, True)  # algos win on small orders


def test_broker_profiles_change_passive_and_dark_routing(md) -> None:  # type: ignore[no-untyped-def]
    i, j = _cell(md)
    q = math.floor(0.03 * float(md.adv20[i, j]))
    shares: dict[str, tuple[float, float]] = {}
    for b in ("BRK_A", "BRK_E", "BRK_D"):
        orders = []
        for k in range(40):
            o = _order(md, i, j, "ALGO_VWAP", q, (time(9, 30), time(15, 50)), tid=f"R{b[-1]}{k:02d}")
            o.broker_id = b
            orders.append(o)
        fills = _ex_q(md).execute(i, orders).fills
        lit = [f for f in fills if f.liquidity != "MIDPOINT"]
        shares[b] = (
            sum(f.liquidity == "ADD" for f in lit) / len(lit),
            sum(f.liquidity == "MIDPOINT" for f in fills) / len(fills),
        )
    assert shares["BRK_A"][0] > shares["BRK_E"][0] + 0.1  # 55% vs 35% passive
    assert shares["BRK_D"][1] > shares["BRK_E"][1]  # high touch routes more to dark pools


def test_close_specialist_pays_less_auction_impact(md) -> None:  # type: ignore[no-untyped-def]
    i, j = _cell(md)
    win = (time(15, 45), time(16, 0))
    px = {}
    for profiles in (False, True):
        o = _order(md, i, j, "MOC", math.floor(0.02 * float(md.adv20[i, j])), win, tid=f"MOC{int(profiles)}")
        o.broker_id = "BRK_B"
        f = _ex_q(md, profiles=profiles).execute(i, [o]).fills[0]
        px[profiles] = (f.price, f.ref_snapshot["auction_price"], f.ref_snapshot["impact_bps"])
    assert px[True][2] == pytest.approx(px[False][2] * 0.85, rel=1e-6)
    assert px[True][0] <= px[False][0]  # a buy: smaller impact, lower price
