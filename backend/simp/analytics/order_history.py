"""One order's execution history: what each fill cost, and how the whole order was executed.

Used by the order lineage endpoint (``GET /api/orders/{pm_order_id}/lineage``): the fill callout and the order
page read it. Prices of fills and trader orders are on the execution date's share basis; the TCA row
(``tca_order``) is on the decision date's basis, so its prices are divided by the PM order's split factor here.

Signs follow the TCA: a cost is positive when the fill is worse than the benchmark (a buy above it, a sell
below it). A markout is positive when the price kept moving the trade's way after the fill (no adverse
selection), as in ``tca_order.markout_*``.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

NY = ZoneInfo("America/New_York")
MARKOUT_MINUTES = (1, 5, 30)
AUCTION_LIQ = ("AUCTION", "CROSS")


def _f(x: Any) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return math.nan
    return v


def _ok(x: float) -> bool:
    return math.isfinite(x) and x > 0


def _cost(s: int, px: float, ref: float) -> float | None:
    """Cost in bps of a price against a benchmark; positive = worse."""
    return s * (px / ref - 1) * 1e4 if _ok(px) and _ok(ref) else None


def _minute(ts: datetime) -> float:
    """Minutes after 09:30 New York (fractional)."""
    t = ts.astimezone(NY)
    return t.hour * 60 + t.minute + t.second / 60 - 570


def _num(x: float | None, nd: int = 4) -> float | None:
    return None if x is None or not math.isfinite(x) else round(x, nd)


def fill_costs(
    pm: dict[str, Any],
    tca: dict[str, Any] | None,
    traders: list[dict[str, Any]],
    children: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    path: np.ndarray | None,
) -> None:
    """Adds ``cost`` to each fill (in place): the fill against each benchmark, how its price was formed, its
    markouts and the order's progress after it. ``path``: the execution date's minute mid (390 values,
    execution basis), or None."""
    s = 1 if pm["side"] == "BUY" else -1
    adj = _f(pm.get("quantity_adjustment_factor")) or 1.0
    dec = _f(pm["decision_price"]) / adj
    tq = tca or {}
    ivwap, dvwap, close = (_f(tq.get(k)) / adj for k in ("vwap_interval", "vwap_day", "close_price"))
    tr = {t["trader_order_id"]: t for t in traders}
    ch = {c["child_order_id"]: c for c in children}
    leg_qty: dict[str, float] = defaultdict(float)
    total_q = _f(pm["quantity"]) * adj
    cum = 0.0
    n = len(fills)
    for k, f in enumerate(fills):
        px, q = _f(f["price"]), _f(f["quantity"])
        ref = f.get("ref_snapshot") or {}
        t = tr.get(f["trader_order_id"], {})
        c = ch.get(f["child_order_id"], {})
        arr = _f(t.get("arrival_price"))
        m = _minute(f["exec_ts"]) if isinstance(f["exec_ts"], datetime) else math.nan
        mi = int(min(max(math.floor(m), 0), 389)) if math.isfinite(m) else None
        mid = _f(ref.get("mid"))
        if not _ok(mid) and path is not None and mi is not None:
            mid = float(path[mi])
        bid, ask = _f(ref.get("bid")), _f(ref.get("ask"))
        half = (ask - mid) / mid * 1e4 if _ok(ask) and _ok(mid) else None
        notional = px * q
        fees, comm = _f(f.get("fees_usd")) or 0.0, _f(f.get("commission_usd")) or 0.0
        explicit = (fees + comm) / notional * 1e4 if notional > 0 else None
        vs_arr = _cost(s, px, arr)
        vs_mid = _cost(s, px, mid)
        # how the price was formed: the half-spread a crossing fill pays (or a passive one earns), what the cost
        # model charged for size, and whatever is left (the minute's move for a passive or late fill, broker
        # profiles' spread multiplier)
        parts: list[dict[str, Any]] = []
        if _ok(half if half is not None else math.nan) and f["liquidity"] not in AUCTION_LIQ:
            h = float(half or 0.0)
            touch = h if f["liquidity"] == "REMOVE" else (-h if f["liquidity"] == "ADD" else 0.0)
            label = {"REMOVE": "Half-spread paid (crossing)", "ADD": "Half-spread earned (passive)"}.get(
                str(f["liquidity"]), "Midpoint (no spread)"
            )
            parts.append({"label": label, "bps": touch})
        charged = ref.get("learned_charged_bps")
        if (
            charged is not None
        ):  # T2 hybrid: learned depth on crossing slices, T1 impact on every slice if asked
            depth = _f(ref.get("learned_depth_bps")) if f["liquidity"] == "REMOVE" else 0.0
            if depth:
                parts.append(
                    {"label": f"Learned depth beyond the touch ({ref.get('cost_model')})", "bps": depth}
                )
            if abs(_f(charged) - depth) > 1e-9:
                parts.append({"label": "T1 participation impact", "bps": _f(charged) - depth})
        elif (
            ref.get("impact_bps") is not None
        ):  # T1: one cost for the order, from the formula or a learned model
            who = ref.get("cost_model") or "SIMP formula"
            what = "Auction impact" if f["liquidity"] in AUCTION_LIQ else "Impact charged by T1"
            parts.append({"label": f"{what} ({who})", "bps": _f(ref["impact_bps"])})
        if parts and vs_mid is not None:
            parts.append(
                {"label": "Other (minute move, broker spread)", "bps": vs_mid - sum(x["bps"] for x in parts)}
            )
        for x in parts:
            x["bps"] = _num(x["bps"], 3)
        mk: dict[str, float | None] = {}
        if path is not None and mi is not None and _ok(float(path[mi])):
            for h in MARKOUT_MINUTES:
                # no minute mid after the close: a closing-auction fill (or one too late in the day) has none
                m1 = float(path[mi + h]) if mi + h <= 389 else math.nan
                mk[f"{h}m"] = _num(s * (m1 / float(path[mi]) - 1) * 1e4, 2) if _ok(m1) else None
        cum += q
        leg_qty[f["trader_order_id"]] += q
        sent = c.get("sent_ts")
        ivol = _f(ref.get("interval_volume"))
        f["cost"] = {
            "fill_no": k + 1,
            "n_fills": n,
            "minute": _num(m, 2),
            "seconds_after_sent": _num((f["exec_ts"] - sent).total_seconds(), 1)
            if isinstance(sent, datetime) and isinstance(f["exec_ts"], datetime)
            else None,
            "notional_usd": _num(notional, 2),
            "mid": _num(mid),
            "bid": _num(bid),
            "ask": _num(ask),
            "half_spread_bps": _num(half, 3),
            "benchmarks": {
                name: {
                    "price": _num(b),
                    "bps": _num(_cost(s, px, b), 3),
                    "usd": _num(s * (px - b) * q, 2) if _ok(b) else None,
                }
                for name, b in (
                    ("mid", mid),
                    ("arrival", arr),
                    ("decision", dec),
                    ("interval_vwap", ivwap),
                    ("day_vwap", dvwap),
                    ("close", close),
                )
            },
            "vs_mid_bps": _num(vs_mid, 3),
            "vs_arrival_bps": _num(vs_arr, 3),
            "fees_usd": _num(fees, 4),
            "commission_usd": _num(comm, 4),
            "explicit_bps": _num(explicit, 3),
            "all_in_vs_arrival_bps": _num(vs_arr + explicit, 3)
            if vs_arr is not None and explicit is not None
            else None,
            "cost_usd_vs_arrival": _num(s * (px - arr) * q + fees + comm, 2) if _ok(arr) else None,
            "formation": parts,
            "participation": _num(q / ivol, 4) if _ok(ivol) else None,
            "markouts_bps": mk,
            "cum_qty": _num(cum, 2),
            "cum_order_pct": _num(cum / total_q, 6) if total_q > 0 else None,
            "cum_leg_pct": _num(leg_qty[f["trader_order_id"]] / _f(t["quantity"]), 6)
            if _ok(_f(t.get("quantity")))
            else None,
        }


def execution_summary(
    pm: dict[str, Any],
    tca: dict[str, Any] | None,
    traders: list[dict[str, Any]],
    children: list[dict[str, Any]],
    fills: list[dict[str, Any]],
) -> dict[str, Any]:
    """How the order was executed: ordered vs executed vs not, the average price against each benchmark in bps
    and $, each trader order (leg), venue and liquidity mix, and the cumulative fill curve. Expects
    :func:`fill_costs` to have run on ``fills``."""
    s = 1 if pm["side"] == "BUY" else -1
    adj = _f(pm.get("quantity_adjustment_factor")) or 1.0
    ordered = _f(pm["quantity"]) * adj
    q = sum(_f(f["quantity"]) for f in fills)
    notional = sum(_f(f["quantity"]) * _f(f["price"]) for f in fills)
    fees = sum(_f(f.get("fees_usd")) or 0.0 for f in fills)
    comm = sum(_f(f.get("commission_usd")) or 0.0 for f in fills)
    avg = notional / q if q else math.nan
    tq = tca or {}
    bench = {
        "decision": _f(pm["decision_price"]) / adj,
        "arrival": _f(tq.get("arrival_price")) / adj,
        "interval_vwap": _f(tq.get("vwap_interval")) / adj,
        "day_vwap": _f(tq.get("vwap_day")) / adj,
        "close": _f(tq.get("close_price")) / adj,
    }
    benchmarks = [
        {
            "name": k,
            "price": _num(b),
            "avg_vs_bps": _num(_cost(s, avg, b), 3),
            "avg_vs_usd": _num(s * (avg - b) * q, 2) if _ok(b) and q else None,
        }
        for k, b in bench.items()
    ]
    # implementation shortfall in $, from the TCA row's components (decision basis: Q, Pd)
    pd_ = _f(pm["decision_price"])
    qx = _f(tq.get("filled_qty")) if tca else q / adj
    qd = _f(pm["quantity"])

    def usd(bps_key: str, qty: float) -> float | None:
        v = _f(tq.get(bps_key))
        return _num(v / 1e4 * qty * pd_, 2) if math.isfinite(v) and _ok(pd_) else None

    shortfall = {
        "delay": {"bps": _num(_f(tq.get("delay_bps")), 3), "usd": usd("delay_bps", qx)},
        "execution": {"bps": _num(_f(tq.get("execution_bps")), 3), "usd": usd("execution_bps", qx)},
        "explicit": {"bps": _num(_f(tq.get("explicit_bps")), 3), "usd": _num(fees + comm, 2)},
        "opportunity": {"bps": _num(_f(tq.get("opportunity_bps")), 3), "usd": usd("opportunity_bps", qd)},
    }
    tot = [x["usd"] for x in shortfall.values() if x["usd"] is not None]
    shortfall["total"] = {"bps": _num(_f(tq.get("is_bps")), 3), "usd": _num(sum(tot), 2) if tot else None}

    by_tid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in fills:
        by_tid[f["trader_order_id"]].append(f)
    kids: dict[str, int] = defaultdict(int)
    for c in children:
        kids[c["trader_order_id"]] += 1
    legs = []
    for t in traders:
        fs = by_tid.get(t["trader_order_id"], [])
        lq = sum(_f(f["quantity"]) for f in fs)
        ln = sum(_f(f["quantity"]) * _f(f["price"]) for f in fs)
        lavg = ln / lq if lq else math.nan
        cont = [f for f in fs if f["liquidity"] not in AUCTION_LIQ]
        cq = sum(_f(f["quantity"]) for f in cont)
        pq = sum(_f(f["quantity"]) for f in cont if f["liquidity"] in ("ADD", "MIDPOINT"))
        tqty = _f(t["quantity"])
        params = t.get("params") or {}
        unfilled = max(tqty - lq, 0.0)
        legs.append(
            {
                "trader_order_id": t["trader_order_id"],
                "strategy": t["strategy"],
                "broker_id": t["broker_id"],
                "start_ts": t["start_ts"],
                "end_ts": t["end_ts"],
                "status": t["status"],
                "quantity": tqty,
                "filled": lq,
                "unfilled": unfilled,
                "fill_rate": _num(lq / tqty, 6) if tqty else None,
                "avg_price": _num(lavg),
                "arrival_price": _num(_f(t["arrival_price"])),
                "vs_arrival_bps": _num(_cost(s, lavg, _f(t["arrival_price"])), 3),
                "vs_interval_vwap_bps": _num(_cost(s, lavg, bench["interval_vwap"]), 3),
                "fees_usd": _num(sum(_f(f.get("fees_usd")) or 0.0 for f in fs), 2),
                "commission_usd": _num(sum(_f(f.get("commission_usd")) or 0.0 for f in fs), 2),
                "commission_bps": t.get("commission_bps"),
                "children": kids.get(t["trader_order_id"], 0),
                "fills": len(fs),
                "passive_share": _num(pq / cq, 4) if cq else None,
                "first_fill": fs[0]["exec_ts"] if fs else None,
                "last_fill": fs[-1]["exec_ts"] if fs else None,
                "rule": params.get("rule"),
                "limit": params.get("limit"),
                "pov_rate": params.get("pov_rate"),
                "why_unfilled": _why_unfilled(t, unfilled) if unfilled > 0.5 else None,
            }
        )

    def mix(key: str) -> list[dict[str, Any]]:
        g: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for f in fills:
            g[str(f[key])].append(f)
        out = []
        for k, fs in g.items():
            gq = sum(_f(f["quantity"]) for f in fs)
            gn = sum(_f(f["quantity"]) * _f(f["price"]) for f in fs)

            def wavg(field: str, fs: list[dict[str, Any]] = fs) -> float | None:
                v = [
                    (f["cost"][field], _f(f["quantity"]) * _f(f["price"]))
                    for f in fs
                    if f.get("cost", {}).get(field) is not None
                ]
                w = sum(x[1] for x in v)
                return _num(sum(a * b for a, b in v) / w, 3) if w else None

            out.append(
                {
                    "key": k,
                    "fills": len(fs),
                    "quantity": gq,
                    "share": _num(gq / q, 6) if q else None,
                    "notional_usd": _num(gn, 2),
                    "avg_price": _num(gn / gq) if gq else None,
                    "vs_mid_bps": wavg("vs_mid_bps"),
                    "vs_arrival_bps": wavg("vs_arrival_bps"),
                }
            )
        return sorted(out, key=lambda r: -r["quantity"])

    step = max(1, len(fills) // 400)
    progress = [
        {"ts": f["exec_ts"], "cum_qty": f["cost"]["cum_qty"], "cum_pct": f["cost"]["cum_order_pct"]}
        for k, f in enumerate(fills)
        if k % step == 0 or k == len(fills) - 1
    ]
    unfilled = max(ordered - q, 0.0)
    return {
        "basis": "execution-date shares",
        "ordered": ordered,
        "executed": q,
        "unexecuted": unfilled,
        "fill_rate": _num(q / ordered, 6) if ordered else None,
        "avg_price": _num(avg),
        "notional_usd": _num(notional, 2),
        "fees_usd": _num(fees, 2),
        "commission_usd": _num(comm, 2),
        "first_fill": fills[0]["exec_ts"] if fills else None,
        "last_fill": fills[-1]["exec_ts"] if fills else None,
        "benchmarks": benchmarks,
        "shortfall": shortfall,
        "legs": legs,
        "by_venue": mix("venue_mic"),
        "by_liquidity": mix("liquidity"),
        "by_fill_model": mix("fill_model"),
        "progress": progress,
        "unexecuted_note": _unexecuted_note(pm, legs, unfilled, ordered, shortfall)
        if unfilled > 0.5
        else None,
    }


def _why_unfilled(t: dict[str, Any], unfilled: float) -> str:
    st = str(t.get("status") or "")
    params = t.get("params") or {}
    if st == "EXPIRED":
        why = "the window ended before it was done"
        if params.get("pov_rate"):
            why += f" (POV capped at {float(params['pov_rate']):.0%} of volume)"
        return why
    if params.get("limit") is not None:
        return f"limit {params['limit']} not reached for the rest"
    if st in ("CANCELLED", "REJECTED"):
        return f"trader order {st.lower()}"
    return f"status {st or 'unknown'}"


def _unexecuted_note(
    pm: dict[str, Any], legs: list[dict[str, Any]], unfilled: float, ordered: float, shortfall: dict[str, Any]
) -> str:
    whys = [
        f"{lg['strategy']} via {lg['broker_id']}: {lg['unfilled']:,.0f} sh, {lg['why_unfilled']}"
        for lg in legs
        if lg["why_unfilled"]
    ]
    if not legs:
        whys = ["no trader order was released"]
    elif sum(lg["quantity"] for lg in legs) < ordered - 0.5:
        whys.append(f"{ordered - sum(lg['quantity'] for lg in legs):,.0f} sh never released to the desk")
    opp = shortfall["opportunity"]
    tail = (
        f" Opportunity cost (the close against the decision price, on the unexecuted part): {opp['bps']:+.1f} bps"
        + (f", ${opp['usd']:,.0f}" if opp.get("usd") is not None else "")
        + "."
        if opp.get("bps") is not None
        else ""
    )
    return (
        f"{unfilled:,.0f} of {ordered:,.0f} sh ({unfilled / ordered:.1%}) not executed. "
        + "; ".join(whys)
        + "."
        + tail
    )


def cached_minute_mids(lake_root: Any, day: date, permno: int) -> np.ndarray | None:
    """The day's Trades Plus minute mid for one name from the T2 bar cache (read only), or None."""
    import polars as pl

    d = lake_root / "bmll" / "tpm_cache" / f"date={day}"
    files = sorted(d.glob("part-*.parquet")) if d.exists() else []
    if not files:
        return None
    df = pl.concat(
        [
            pl.scan_parquet(f).filter(pl.col("permno") == permno).select("Minute", "Mid").collect()
            for f in files
        ]
    )
    df = df.unique("Minute", keep="first").filter(pl.col("Minute").is_between(0, 389))
    if not df.height:
        return None
    a = np.full(390, np.nan)
    a[df["Minute"].to_numpy().astype(int)] = df["Mid"].cast(pl.Float64).to_numpy()
    # carry the last mid through minutes without a quote
    idx = np.where(np.isfinite(a), np.arange(390), 0)
    np.maximum.accumulate(idx, out=idx)
    a = a[idx]
    first = np.flatnonzero(np.isfinite(a))
    if not len(first):
        return None
    a[: first[0]] = a[first[0]]
    return a
