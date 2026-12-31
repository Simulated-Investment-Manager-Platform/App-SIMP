"""Per-book reporting: performance against the S&P 500, the paper-versus-actual gap, the cost
breakdown that explains it, and sector attribution.

* Performance: annualised return, the benchmark's, active return, tracking error, information
  ratio (annualised mean active return / tracking error), beta, volatility, maximum drawdown,
  exposures, turnover, fees and stock-borrow cost.
* Implementation: the paper portfolio (the same PM run with every order filled at its decision
  price, no costs; Engine(paper=True)) against the actual book. The gap is the book's total cost
  of turning decisions into positions. The order-level TCA splits it into delay (decision to
  arrival), execution (arrival to fill: impact and spread), explicit (fees and commission) and
  missed trades (opportunity cost of unfilled quantity); the rest ("other") is compounding,
  cash-scaling and the paper holding names the actual book never bought.
* Attribution (Brinson-Fachler, daily, summed): allocation (w_p,s - w_b,s)(r_b,s - R_b) and
  selection C_p,s - w_p,s r_b,s by sector against S&P cap weights, plus cash; they add up to the
  holdings-based active return. The difference to the NAV-based active return is intraday trading,
  costs, fees and borrow.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date
from typing import Any

import numpy as np

from simp.analytics.fund import ann_return, max_drawdown
from simp.config.run_config import RunConfig
from simp.data.market import MarketData
from simp.data.sectors import SECTOR_NAMES, SECTORS, UNKNOWN
from simp.runs.engine import EngineOutput

TD = 252


def _bench(out: EngineOutput, cfg: RunConfig, start: date) -> tuple[dict[date, float], str]:
    rows = [r for r in out.nav if r.date >= start]
    official = [r.bench_return_official for r in rows]
    if cfg.benchmark == "SP500_TR" and all(x is not None and math.isfinite(x) for x in official):
        return {r.date: float(r.bench_return_official or 0.0) for r in rows}, "S&P 500 TR (official)"
    return {r.date: float(r.bench_return_tr) for r in rows}, "CRSP S&P 500 cap-weighted with dividends"


def _perf(rows: list[dict[str, Any]], bench: dict[date, float]) -> dict[str, Any]:
    r = np.array([x["ret"] for x in rows], float)
    b = np.array([bench.get(x["date"], 0.0) for x in rows], float)
    a = r - b
    te = float(np.std(a, ddof=1) * math.sqrt(TD)) if len(a) > 2 else float("nan")
    level = np.cumprod(1 + r)
    navs = np.array([x["nav"] for x in rows], float)
    avg_nav = float(navs.mean()) if len(navs) else float("nan")
    years = len(rows) / TD
    vb = float(np.var(b, ddof=1)) if len(b) > 2 else 0.0
    gross = np.array([(x["long_value"] + x["short_value"]) / x["nav"] for x in rows if x["nav"]], float)
    net = np.array([(x["long_value"] - x["short_value"]) / x["nav"] for x in rows if x["nav"]], float)

    def per_year(key: str) -> float:
        return float(sum(x[key] for x in rows)) / avg_nav / years * 1e4 if avg_nav and years else float("nan")

    return {
        "sessions": len(rows),
        "annual_return": ann_return(r),
        "benchmark_annual_return": ann_return(b),
        "active_return_bps": (ann_return(r) - ann_return(b)) * 1e4,
        "te_bps": te * 1e4,
        "information_ratio": float(a.mean() * TD / te) if te and math.isfinite(te) and te > 0 else None,
        "volatility": float(np.std(r, ddof=1) * math.sqrt(TD)) if len(r) > 2 else float("nan"),
        "beta": float(np.cov(r, b)[0, 1] / vb) if vb > 0 else None,
        "max_drawdown": max_drawdown(level) if len(level) else float("nan"),
        "ending_nav": float(navs[-1]) if len(navs) else float("nan"),
        "avg_gross_exposure": float(gross.mean()) if gross.size else float("nan"),
        "avg_net_exposure": float(net.mean()) if net.size else float("nan"),
        "turnover_pa": float(sum(x["turnover"] for x in rows)) / 2 / avg_nav / years
        if avg_nav
        else float("nan"),
        "fees_bps_pa": per_year("fees"),
        "borrow_bps_pa": per_year("borrow"),
        "explicit_costs_bps_pa": per_year("trading_cost"),
    }


def _attribution(
    md: MarketData, rows: list[dict[str, Any]], pos: list[tuple[int, np.ndarray, np.ndarray]], start: date
) -> dict[str, Any]:
    sec_names = SECTORS + [UNKNOWN]
    sec_idx = {s: k for k, s in enumerate(sec_names)}
    sec = np.array([sec_idx.get(s, sec_idx[UNKNOWN]) for s in (md.sector or [UNKNOWN] * md.N)], int)
    K = len(sec_names)
    alloc = np.zeros(K)
    select = np.zeros(K)
    act_w = np.zeros(K)
    cash_alloc = 0.0
    hold_active = 0.0
    n = 0
    nav_by_i = {md.cal.index(x["date"]): x["nav"] for x in rows}
    by_i = {i: (idx, sh) for i, idx, sh in pos}
    for i in sorted(nav_by_i):
        if i - 1 not in by_i or md.sessions[i] < start:
            continue
        nav0 = nav_by_i.get(i - 1)
        if not nav0:
            continue
        idx, sh = by_i[i - 1]
        p0 = np.nan_to_num(md.prc[i - 1, idx])
        r = np.nan_to_num(md.ret[i])
        w = np.zeros(md.N)
        w[idx] = sh * p0 / nav0
        mem = md.member[i - 1]
        cap = np.where(mem, np.nan_to_num(md.shrout[i - 1]) * np.nan_to_num(md.prc[i - 1]), 0.0)
        if cap.sum() <= 0:
            continue
        b = cap / cap.sum()
        Rb = float(b @ r)
        wp_s = np.bincount(sec, weights=w, minlength=K)
        cp_s = np.bincount(sec, weights=w * r, minlength=K)
        wb_s = np.bincount(sec, weights=b, minlength=K)
        cb_s = np.bincount(sec, weights=b * r, minlength=K)
        rb_s = np.where(wb_s > 0, cb_s / np.where(wb_s > 0, wb_s, 1.0), Rb)
        w_cash = 1.0 - float(w.sum())
        alloc += (wp_s - wb_s) * (rb_s - Rb)
        select += cp_s - wp_s * rb_s
        act_w += wp_s - wb_s
        cash_alloc += w_cash * (0.0 - Rb)
        hold_active += float(cp_s.sum()) - Rb
        n += 1
    if n == 0:
        return {"available": False}
    years = n / TD
    rows_out = [
        {
            "sector": s,
            "name": SECTOR_NAMES.get(s, s),
            "avg_active_weight": float(act_w[k] / n),
            "allocation_bps": float(alloc[k] * 1e4),
            "selection_bps": float(select[k] * 1e4),
            "total_bps": float((alloc[k] + select[k]) * 1e4),
        }
        for k, s in enumerate(sec_names)
        if abs(act_w[k]) > 1e-12 or abs(alloc[k]) + abs(select[k]) > 1e-12
    ]
    rows_out.append(
        {
            "sector": "CASH",
            "name": "Cash",
            "avg_active_weight": None,
            "allocation_bps": cash_alloc * 1e4,
            "selection_bps": 0.0,
            "total_bps": cash_alloc * 1e4,
        }
    )
    return {
        "available": True,
        "sessions": n,
        "method": "Brinson-Fachler, daily, arithmetic sum over the window; S&P cap weights from CRSP",
        "sectors_known": bool(md.sector) and any(s != UNKNOWN for s in md.sector),
        "allocation_bps": float(alloc.sum() * 1e4 + cash_alloc * 1e4),
        "selection_bps": float(select.sum() * 1e4),
        "holdings_active_bps": hold_active * 1e4,
        "holdings_active_bps_pa": hold_active * 1e4 / years,
        "by_sector": sorted(rows_out, key=lambda x: -abs(x["total_bps"])),
    }


def _implementation(
    rows: list[dict[str, Any]],
    paper: list[dict[str, Any]] | None,
    tca: list[dict[str, Any]],
    start: date,
) -> dict[str, Any]:
    if not paper:
        return {"available": False}
    pr = [x for x in paper if x["date"] >= start]
    ra = np.array([x["ret"] for x in rows], float)
    rp = np.array([x["ret"] for x in pr], float)
    avg_nav = float(np.mean([x["nav"] for x in rows])) if rows else 0.0
    years = len(rows) / TD
    comp: dict[str, float] = defaultdict(float)
    for t in tca:
        if t["date"] < start:
            continue
        n = float(t["notional"] or 0.0)
        for k in ("delay_bps", "execution_bps", "explicit_bps", "opportunity_bps"):
            v = t.get(k)
            if v is not None and math.isfinite(float(v)):
                comp[k] += float(v) / 1e4 * n
    scale = 1e4 / avg_nav / years if avg_nav and years else float("nan")
    gap = (ann_return(rp) - ann_return(ra)) * 1e4
    parts = {
        "delay_bps_pa": comp["delay_bps"] * scale,
        "execution_bps_pa": comp["execution_bps"] * scale,
        "explicit_bps_pa": comp["explicit_bps"] * scale,
        "missed_trades_bps_pa": comp["opportunity_bps"] * scale,
    }
    return {
        "available": True,
        "paper_annual_return": ann_return(rp),
        "actual_annual_return": ann_return(ra),
        "gap_bps_pa": gap,
        **parts,
        "other_bps_pa": gap - sum(parts.values()),
        "paper_ending_nav": float(pr[-1]["nav"]) if pr else None,
    }


def book_reports(
    cfg: RunConfig,
    md: MarketData,
    out: EngineOutput,
    paper: EngineOutput | None,
    tca_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    start = cfg.window.start
    bench, label = _bench(out, cfg, start)
    pm_book = {o.pm_order_id: o.book_id or next(iter(out.books)) for o in out.pm_orders}
    tca_by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in tca_rows:
        tca_by[pm_book.get(t["pm_order_id"], next(iter(out.books)))].append(t)
    to_book = {t.trader_order_id: pm_book.get(t.pm_order_id) for t in out.trader_orders}
    mix: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    crossed: dict[str, float] = defaultdict(float)
    strat = {t.trader_order_id: str(t.strategy) for t in out.trader_orders}
    for f in out.fills:
        b = to_book.get(f.trader_order_id)
        if b is None:
            continue
        v = abs(f.quantity * f.price)
        mix[b][strat.get(f.trader_order_id, "?")] += v
        if f.fill_model == "NETTING_CROSS":
            crossed[b] += v
    out_books = []
    for b, rows_all in out.books.items():
        rows = [x for x in rows_all if x["date"] >= start]
        if len(rows) < 3:
            continue
        perf = _perf(rows, bench)
        tot = sum(mix[b].values())
        out_books.append(
            {
                "book_id": b,
                "meta": out.book_meta.get(b, {}),
                "benchmark": label,
                "performance": perf,
                "implementation": _implementation(
                    rows, (paper.books.get(b) if paper else None), tca_by[b], start
                ),
                "attribution": _attribution(md, rows_all, out.book_positions.get(b, []), start),
                "desk_mix": {k: v / tot for k, v in sorted(mix[b].items(), key=lambda kv: -kv[1])}
                if tot
                else {},
                "crossed_with_other_books_usd": crossed[b] if cfg.strategy == "multi_book" else 0.0,
                "crossed_share_of_traded": crossed[b] / tot if tot and cfg.strategy == "multi_book" else 0.0,
            }
        )
    return {"benchmark": label, "books": out_books}


def book_daily_rows(run_id: str, out: EngineOutput, paper: EngineOutput | None) -> list[dict[str, Any]]:
    rows = []
    for b, days in out.books.items():
        p = {x["date"]: x for x in (paper.books.get(b, []) if paper else [])}
        for x in days:
            q = p.get(x["date"])
            rows.append(
                dict(
                    run_id=run_id,
                    book_id=b,
                    date=x["date"],
                    nav=x["nav"],
                    flow_usd=x["flow"],
                    book_return=x["ret"],
                    paper_nav=q["nav"] if q else None,
                    paper_return=q["ret"] if q else None,
                    cash=x["cash"],
                    long_value=x["long_value"],
                    short_value=x["short_value"],
                    fees_usd=x["fees"],
                    borrow_usd=x["borrow"],
                    trading_cost_usd=x["trading_cost"],
                    turnover_usd=x["turnover"],
                    realised_pnl_usd=x.get("realised"),
                    unrealised_pnl_usd=x.get("unrealised"),
                    income_usd=x.get("income"),
                )
            )
    return rows
