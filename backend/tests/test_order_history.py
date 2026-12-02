"""One order's execution history (simp/analytics/order_history.py): each fill's cost and the order summary."""

from __future__ import annotations

from datetime import UTC, date, datetime

import numpy as np
import pytest

from simp.analytics.order_history import cached_minute_mids, execution_summary, fill_costs


def _ts(h: int, m: int, s: int = 0) -> datetime:
    return datetime(2024, 1, 3, h + 5, m, s, tzinfo=UTC)  # New York is UTC-5 in January


def _case(side: str = "BUY"):  # type: ignore[no-untyped-def]
    pm = {
        "pm_order_id": "P",
        "side": side,
        "quantity": 500.0,  # decision basis; a 2-for-1 split before execution: 1,000 execution-date shares
        "quantity_adjustment_factor": 2.0,
        "decision_price": 200.0,  # = 100 on the execution basis
    }
    tca = {"vwap_interval": 202.0, "vwap_day": 201.0, "close_price": 204.0, "arrival_price": 200.4, "filled_qty": 400.0,
           "delay_bps": 20.0, "execution_bps": 30.0, "explicit_bps": 1.0, "opportunity_bps": 40.0, "is_bps": 91.0}  # fmt: skip
    traders = [{"trader_order_id": "T", "strategy": "ALGO_VWAP", "broker_id": "B", "quantity": 1000.0, "arrival_price": 100.2,
                "start_ts": _ts(10, 0), "end_ts": _ts(15, 50), "status": "EXPIRED", "params": {"rule": "r"}, "commission_bps": 1.0}]  # fmt: skip
    children = [{"child_order_id": "C1", "trader_order_id": "T", "sent_ts": _ts(10, 0)},
                {"child_order_id": "C2", "trader_order_id": "T", "sent_ts": _ts(10, 5)}]  # fmt: skip
    fills = [
        {"fill_id": "F1", "child_order_id": "C1", "trader_order_id": "T", "exec_ts": _ts(10, 0, 30), "price": 100.6,
         "quantity": 500.0, "liquidity": "REMOVE", "fees_usd": 1.5, "commission_usd": 5.0, "venue_mic": "XNAS",
         "fill_model": "T2_REPLAY", "side": side,
         "ref_snapshot": {"mid": 100.5, "bid": 100.45, "ask": 100.55, "learned_charged_bps": 4.0, "learned_depth_bps": 4.0,
                          "cost_model": "m", "interval_volume": 5000.0}},
        {"fill_id": "F2", "child_order_id": "C2", "trader_order_id": "T", "exec_ts": _ts(10, 5, 30), "price": 100.45,
         "quantity": 300.0, "liquidity": "ADD", "fees_usd": -0.6, "commission_usd": 3.0, "venue_mic": "DARK",
         "fill_model": "T2_REPLAY", "side": side, "ref_snapshot": {"mid": 100.5, "bid": 100.45, "ask": 100.55}},
    ]  # fmt: skip
    path = np.full(390, 100.5)
    path[31:] = 101.0  # the mid rises after 10:00
    return pm, tca, traders, children, fills, path


def test_each_fill_is_costed_against_every_benchmark() -> None:
    pm, tca, traders, children, fills, path = _case()
    fill_costs(pm, tca, traders, children, fills, path)
    c = fills[0]["cost"]
    assert c["fill_no"] == 1 and c["n_fills"] == 2
    b = c["benchmarks"]
    assert b["mid"]["bps"] == pytest.approx((100.6 / 100.5 - 1) * 1e4, abs=1e-3)
    assert b["arrival"]["bps"] == pytest.approx((100.6 / 100.2 - 1) * 1e4, abs=1e-3)
    assert b["decision"]["price"] == 100.0  # the decision price on the execution basis
    assert b["interval_vwap"]["price"] == 101.0 and b["close"]["price"] == 102.0
    assert b["arrival"]["usd"] == pytest.approx(0.4 * 500, abs=1e-6)
    assert c["cost_usd_vs_arrival"] == pytest.approx(0.4 * 500 + 6.5, abs=1e-6)
    assert c["explicit_bps"] == pytest.approx(6.5 / (100.6 * 500) * 1e4, abs=1e-3)
    assert c["seconds_after_sent"] == 30.0 and c["participation"] == pytest.approx(0.1)
    # the price: half-spread (~5 bps) + the learned depth (4 bps) + the rest = vs mid
    parts = {p["label"].split(" (")[0]: p["bps"] for p in c["formation"]}
    assert parts["Half-spread paid"] == pytest.approx(0.05 / 100.5 * 1e4, abs=1e-3)
    assert parts["Learned depth beyond the touch"] == 4.0
    assert sum(p["bps"] for p in c["formation"]) == pytest.approx(c["vs_mid_bps"], abs=1e-2)
    # markouts: the mid moved up 0.5 between minute 30 and 31: a buy's markout is positive
    assert c["markouts_bps"]["1m"] == pytest.approx((101.0 / 100.5 - 1) * 1e4, abs=0.01)
    assert (
        c["cum_qty"] == 500
        and c["cum_order_pct"] == pytest.approx(0.5)
        and c["cum_leg_pct"] == pytest.approx(0.5)
    )
    # the passive fill earns the half-spread
    p2 = fills[1]["cost"]["formation"][0]
    assert p2["label"].startswith("Half-spread earned") and p2["bps"] < 0


def test_a_sell_has_the_opposite_sign() -> None:
    pm, tca, traders, children, fills, path = _case("SELL")
    fill_costs(pm, tca, traders, children, fills, path)
    assert fills[0]["cost"]["benchmarks"]["arrival"]["bps"] == pytest.approx(
        -(100.6 / 100.2 - 1) * 1e4, abs=1e-3
    )
    assert fills[0]["cost"]["markouts_bps"]["1m"] < 0  # the price rose after a sell


def test_the_summary_says_what_was_and_was_not_executed() -> None:
    pm, tca, traders, children, fills, path = _case()
    fill_costs(pm, tca, traders, children, fills, path)
    x = execution_summary(pm, tca, traders, children, fills)
    assert (
        x["ordered"] == 1000
        and x["executed"] == 800
        and x["unexecuted"] == 200
        and x["fill_rate"] == pytest.approx(0.8)
    )
    avg = (100.6 * 500 + 100.45 * 300) / 800
    assert x["avg_price"] == pytest.approx(avg, abs=1e-4)
    arr = next(b for b in x["benchmarks"] if b["name"] == "arrival")
    assert arr["price"] == pytest.approx(100.2) and arr["avg_vs_bps"] == pytest.approx(
        (avg / 100.2 - 1) * 1e4, abs=1e-3
    )
    (leg,) = x["legs"]
    assert leg["filled"] == 800 and leg["unfilled"] == 200 and leg["fills"] == 2 and leg["children"] == 2
    assert leg["passive_share"] == pytest.approx(300 / 800) and "window ended" in leg["why_unfilled"]
    assert {v["key"]: v["quantity"] for v in x["by_venue"]} == {"XNAS": 500, "DARK": 300}
    assert x["shortfall"]["explicit"]["usd"] == pytest.approx(8.9)
    # execution $ = 30 bps of the decision price on the executed (decision-basis) shares
    assert x["shortfall"]["execution"]["usd"] == pytest.approx(30e-4 * 400 * 200)
    assert x["shortfall"]["opportunity"]["usd"] == pytest.approx(40e-4 * 500 * 200)
    assert "200 of 1,000 sh (20.0%) not executed" in x["unexecuted_note"]
    assert x["progress"][-1]["cum_qty"] == 800


def test_minute_mids_come_from_the_t2_bar_cache(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import polars as pl

    d = tmp_path / "bmll" / "tpm_cache" / "date=2024-01-03"
    d.mkdir(parents=True)
    pl.DataFrame({"permno": [7, 7, 8], "Minute": [5, 9, 5], "Mid": [10.0, 11.0, 99.0]}).write_parquet(
        d / "part-a.parquet"
    )
    a = cached_minute_mids(tmp_path, date(2024, 1, 3), 7)
    assert a is not None and a[0] == 10.0 and a[8] == 10.0 and a[9] == 11.0 and a[389] == 11.0
    assert cached_minute_mids(tmp_path, date(2024, 1, 4), 7) is None


def test_a_closing_auction_fill_has_no_markouts() -> None:
    """There is no minute mid after the close, so a 16:00 fill's markouts are unknown, not zero."""
    pm, tca, traders, children, fills, path = _case()
    fills[1].update(exec_ts=_ts(16, 0), liquidity="AUCTION")
    fill_costs(pm, tca, traders, children, fills, path)
    assert fills[1]["cost"]["markouts_bps"] == {"1m": None, "5m": None, "30m": None}
    assert fills[0]["cost"]["markouts_bps"]["30m"] is not None  # a 10:00 fill still has all three
