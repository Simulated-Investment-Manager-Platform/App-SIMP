"""Stratified L3 sample plan for the Phase 3 fill model (docs/fill-probability-data.md, B3).

Names: S&P members in the window, in 4 strata of tick-constrained (median spread <= 1.2 ticks)
or not x ADV above or below the median of that tick group, an equal number per stratum (names a run
traded most are taken first when a run is given, the rest by a seeded draw). Days: the quarterly
rebalance sessions in the window, the two most volatile sessions, then ordinary sessions spread
evenly across the months.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np
import polars as pl

from simp.accounting.calendar import quarterly_effective_dates
from simp.data.market import MarketData

TICK = 0.01
STRATA = ("constrained_high_adv", "constrained_low_adv", "wide_high_adv", "wide_low_adv")


def _days(md: MarketData, i0: int, i1: int, n: int) -> list[tuple[int, str]]:
    cal = md.cal
    reb = [cal.index(d) for d in quarterly_effective_dates(cal, md.sessions[i0], md.sessions[i1])]
    vol = np.nanmedian(np.where(md.member[i0 : i1 + 1], md.vol_intraday[i0 : i1 + 1], np.nan), axis=1)
    order = [i0 + int(k) for k in np.argsort(-np.nan_to_num(vol, nan=-1.0))]
    picked: list[tuple[int, str]] = []
    n_reb = min(len(reb), max(1, n // 6))
    picked += [(i, "rebalance") for i in reb[-n_reb:]]
    for i in order:
        if len([p for p in picked if p[1] == "high_vol"]) >= min(2, max(1, n // 12)):
            break
        if i not in {p[0] for p in picked}:
            picked.append((i, "high_vol"))
    taken = {p[0] for p in picked}
    pool = [i for i in range(i0, i1 + 1) if i not in taken and md.sessions[i].weekday() in (1, 2, 3)]
    rest = max(n - len(picked), 0)
    if rest and pool:
        idx = np.linspace(0, len(pool) - 1, rest).round().astype(int)
        picked += [(pool[k], "ordinary") for k in sorted(set(idx.tolist()))]
    return sorted(picked[:n])


def strata(
    md: MarketData, start: date, end: date
) -> tuple[int, int, np.ndarray, dict[int, str], np.ndarray, np.ndarray]:
    """Session index range of the window, candidate name columns, each one's stratum, median spread in
    ticks and median ADV20 over the window."""
    cal = md.cal
    i0, i1 = cal.index(cal.on_or_after(start)), cal.index(cal.on_or_before(end))
    win = slice(i0, i1 + 1)
    mem = md.member[win].any(axis=0) & md.mapped
    ticks = np.nanmedian(md.spread_bps[win] * md.prc[win] / 1e4 / TICK, axis=0)
    adv = np.nanmedian(md.adv20[win], axis=0)
    cand = np.flatnonzero(mem & np.isfinite(ticks) & np.isfinite(adv))
    constrained = ticks <= 1.2
    # ADV is split at the median *within* each tick group: constrained names are nearly all high-volume, so an
    # overall split would leave the constrained / lower-volume stratum almost empty
    med = {
        g: float(np.median(adv[cand][constrained[cand] == g])) if (constrained[cand] == g).any() else 0.0
        for g in (True, False)
    }
    stratum = {
        int(
            j
        ): f"{'constrained' if constrained[j] else 'wide'}_{'high' if adv[j] >= med[bool(constrained[j])] else 'low'}_adv"
        for j in cand
    }
    return i0, i1, cand, stratum, ticks, adv


def sample_plan(
    md: MarketData,
    smap: pl.DataFrame,
    start: date,
    end: date,
    n_names: int,
    n_days: int,
    traded: dict[int, float] | None = None,
    seed: int = 7,
) -> pl.DataFrame:
    """Rows (ticker, mic, date, permno, stratum, day_kind, spread_ticks, adv20) for the L3 pull."""
    i0, i1, cand, stratum, ticks, adv = strata(md, start, end)
    rng = np.random.default_rng(seed)
    per = max(n_names // len(STRATA), 1)
    names: list[int] = []
    for st in STRATA:
        js = [j for j in cand if stratum[int(j)] == st]
        first = sorted(js, key=lambda j: -(traded or {}).get(int(md.permnos[j]), 0.0))
        first = [j for j in first if (traded or {}).get(int(md.permnos[j]), 0.0) > 0][: per // 2]
        others = [j for j in js if j not in first]
        draw = (
            list(rng.choice(others, size=min(per - len(first), len(others)), replace=False)) if others else []
        )
        names += [int(j) for j in first + draw]
    days = _days(md, i0, i1, n_days)
    tick_of = {
        (int(p), d0, d1): t
        for p, t, d0, d1 in smap.select("permno", "ticker", "valid_from", "valid_to").iter_rows()
    }
    rows: list[dict[str, Any]] = []
    for j in names:
        p = int(md.permnos[j])
        for i, kind in days:
            d = md.sessions[i]
            if not np.isfinite(md.prc[i, j]):
                continue
            t = next(
                (t for (pp, d0, d1), t in tick_of.items() if pp == p and d0 <= d <= d1 and t), md.tickers[j]
            )
            rows.append(
                {
                    "ticker": t,
                    "mic": md.primary[j],
                    "date": d,
                    "permno": p,
                    "stratum": stratum[j],
                    "day_kind": kind,
                    "spread_ticks": round(float(ticks[j]), 3),
                    "adv20": round(float(adv[j])),
                }
            )
    return pl.DataFrame(rows)
