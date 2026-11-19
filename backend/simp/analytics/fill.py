"""Fill-probability TCA (docs/fill-probability.md): how often passive postings filled, against
what the fill model predicted, and what non-fills cost.

Inputs are the postings recorded on child orders (``ChildOrder.fill_estimate["postings"]``, one
``[minute, posted_qty, p_full, e_frac, filled_qty]`` per posting) and the order-level TCA rows.

Predicted versus realised: in a simulated run the realised outcome is drawn from the same model,
so the calibration table is a *self-consistency* check (it catches sampling bugs and shows the
effect of the trade-through channel, which fills on the realised price path). It becomes a real
calibration check once fills from T3 (bmll2.simulation) or real executions are imported.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

CAL_EDGES = (0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0000001)
SIZE_EDGES = (0, 100, 500, 2_000, 10_000, math.inf)
SIZE_LABELS = ("<=100", "100-500", "500-2k", "2k-10k", ">10k")


def posting_rows(
    children: Iterable[Any], strategy_of: Mapping[str, str], broker_of: Mapping[str, str]
) -> list[dict[str, Any]]:
    """One row per passive posting. ``children`` are ChildOrder records or row mappings."""
    out: list[dict[str, Any]] = []
    for c in children:
        get = c.get if isinstance(c, Mapping) else lambda k, c=c: getattr(c, k)
        fe = get("fill_estimate")
        if not fe or not fe.get("postings"):
            continue
        to = str(get("trader_order_id"))
        flags = fe.get("flags") or []
        for minute, q, pf, ef, f in fe["postings"]:
            out.append(
                {
                    "venue": get("venue_mic"),
                    "strategy": strategy_of.get(to, ""),
                    "broker": broker_of.get(to, ""),
                    "level": "MID" if fe.get("dark") else f"L{fe.get('level', 1)}",
                    "half_hour": _half_hour(float(minute)),
                    "size": _size(float(q)),
                    "posted": float(q),
                    "p_full": float(pf),
                    "e_frac": float(ef),
                    "filled": float(f),
                    "source": fe.get("source", ""),
                    "fallback": "NO_BMLL_FILL_DATA" in flags,
                }
            )
    return out


def _half_hour(minute: float) -> str:
    b = min(max(int(minute // 30), 0), 12)
    h, m = divmod(9 * 60 + 30 + 30 * b, 60)
    return f"{h:02d}:{m:02d}"


def _size(q: float) -> str:
    for lo, hi, lab in zip(SIZE_EDGES[:-1], SIZE_EDGES[1:], SIZE_LABELS, strict=True):
        if lo < q <= hi:
            return lab
    return SIZE_LABELS[0]


def _agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
    posted = sum(r["posted"] for r in rows)
    filled = sum(r["filled"] for r in rows)
    exp = sum(r["e_frac"] * r["posted"] for r in rows)
    full = sum(r["p_full"] * r["posted"] for r in rows)
    return {
        "postings": len(rows),
        "posted_qty": posted,
        "filled_qty": filled,
        "fill_rate": filled / posted if posted else None,
        "pred_fill_rate": exp / posted if posted else None,
        "pred_full_rate": full / posted if posted else None,
        "full_fill_share": (sum(1 for r in rows if r["filled"] >= r["posted"] - 1e-9) / len(rows))
        if rows
        else None,
    }


def _by(rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    g: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        g[str(r[key])].append(r)
    return [{"key": k, **_agg(v)} for k, v in sorted(g.items())]


def _wavg(rows: Iterable[Mapping[str, Any]], col: str) -> float | None:
    num = den = 0.0
    for r in rows:
        v, w = r.get(col), r.get("exec_notional")
        if v is None or w is None:
            continue
        v, w = float(v), float(w)
        if math.isfinite(v) and math.isfinite(w) and w > 0:
            num += v * w
            den += w
    return num / den if den else None


def fill_report(
    postings: list[dict[str, Any]], tca_rows: Iterable[Mapping[str, Any]], model: str
) -> dict[str, Any]:
    if model == "always" or not postings:
        return {
            "available": False,
            "model": model,
            "reason": "every passive posting is assumed to fill"
            if model == "always"
            else "no passive postings in this run",
        }
    cal = []
    for lo, hi in zip(CAL_EDGES[:-1], CAL_EDGES[1:], strict=True):
        b = [r for r in postings if lo <= r["e_frac"] < hi]
        if b:
            a = _agg(b)
            cal.append(
                {
                    "lo": lo,
                    "hi": min(hi, 1.0),
                    "n": a["postings"],
                    "posted_qty": a["posted_qty"],
                    "predicted": a["pred_fill_rate"],
                    "realised": a["fill_rate"],
                }
            )
    rows = [r for r in tca_rows if r.get("fill_model")]
    fb_qty = sum(r["posted"] for r in postings if r["fallback"])
    tot = _agg(postings)
    return {
        "available": True,
        "model": model,
        "total": tot,
        "fallback_share": fb_qty / tot["posted_qty"] if tot["posted_qty"] else 0.0,
        "sources": _by(postings, "source"),
        "by_venue": _by(postings, "venue"),
        "by_strategy": _by(postings, "strategy"),
        "by_broker": _by(postings, "broker"),
        "by_level": _by(postings, "level"),
        "by_half_hour": _by(postings, "half_hour"),
        "by_size": sorted(_by(postings, "size"), key=lambda x: SIZE_LABELS.index(x["key"])),
        "calibration": cal,
        "costs": {
            "orders": len(rows),
            "nonfill_cost_bps": _wavg(rows, "nonfill_cost_bps"),
            "spread_capture_bps": _wavg(rows, "spread_capture_bps"),
            "passive_markout_60s_bps": _wavg(rows, "passive_markout_60s"),
            "cleanup_qty": sum(float(r.get("cleanup_qty") or 0) for r in rows),
        },
        "nonfill_note": "T1 crosses a missed posting's remainder on a cleanup child (attributed here); T2 "
        "catches it up on the next minute's slice, so that cost stays in the execution cost",
        "calibration_note": "simulated fills are drawn from the model: this is a self-consistency check, "
        "not a validation (see docs/fill-probability-data.md, Tier C)",
    }
