"""Signals and portfolio construction for signal books (simp/strategies/books).

Everything here reads market data up to the decision session ``i`` only (callers run
``md.guard(i)`` first). Signals are cross-sectional over the book's universe:

* ``reversal``  minus the total return over the last ``lookback`` sessions (default 5)
* ``momentum``  total return from ``lookback`` to ``skip`` sessions ago (default 12-1 months)
* ``low_vol``   minus the volatility of daily returns over ``lookback`` sessions (default 252)

A name needs at least ``min(lookback, 20)`` returns in the window; with less history (the start
of a run) the signal uses what there is, and the book is flagged SHORT_HISTORY.

Construction turns z-scores into signed weights (fractions of NAV):

* ``tilt``       benchmark weight x exp(lambda z), long-only, renormalised and capped at
                 ``max_weight``; lambda is set by bisection so the ex-ante tracking error against
                 the S&P (one-factor risk model from trailing returns) is ``te_target_bps``
* ``top``        the top ``quantile`` by z, cap- or equal-weighted, scaled to ``gross_long``
* ``long_short`` long the top and short the bottom ``quantile``, each leg cap- or
                 equal-weighted and scaled to ``gross_long`` / ``gross_short``
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from simp.config.run_config import BookConfig
from simp.data.market import MarketData

TRADING_DAYS = 252


@dataclass
class Built:
    weights: np.ndarray  # (N,) signed fraction of NAV
    flags: list[str] = field(default_factory=list)
    info: dict[str, float] = field(default_factory=dict)


def _window(md: MarketData, i: int, lookback: int, skip: int) -> np.ndarray:
    hi = i - skip + 1
    lo = max(0, hi - lookback)
    if hi <= lo:
        return np.full((0, md.N), np.nan)
    out: np.ndarray = md.ret[lo:hi]
    return out


def signal(md: MarketData, i: int, kind: str, lookback: int, skip: int) -> tuple[np.ndarray, bool]:
    """(signal per name, short history?)"""
    r = _window(md, i, lookback, skip)
    n_ok = np.isfinite(r).sum(axis=0)
    need = min(lookback, 20)
    short = r.shape[0] < lookback
    if kind == "low_vol":
        with np.errstate(invalid="ignore"):
            s = -np.nanstd(r, axis=0, ddof=1) if r.shape[0] > 1 else np.full(md.N, np.nan)
    else:
        with np.errstate(invalid="ignore"):
            cum = np.nanprod(1 + np.nan_to_num(r, nan=0.0), axis=0) - 1
        s = -cum if kind == "reversal" else cum
    s = np.where(n_ok >= need, s, np.nan)
    return s, short


def zscore(s: np.ndarray, universe: np.ndarray) -> np.ndarray:
    z = np.full(len(s), np.nan)
    ok = universe & np.isfinite(s)
    if ok.sum() < 3:
        return z
    x = s[ok]
    sd = x.std()
    z[ok] = np.clip((x - x.mean()) / sd, -3, 3) if sd > 0 else 0.0
    return z


def cap_and_redistribute(w: np.ndarray, cap: float, total: float) -> np.ndarray:
    """Non-negative weights summing to ``total`` with none above ``cap`` (as far as feasible)."""
    w = np.where(w > 0, w, 0.0)
    if w.sum() <= 0:
        return w
    w = w / w.sum() * total
    for _ in range(50):
        over = w > cap + 1e-12
        if not over.any():
            break
        excess = float((w[over] - cap).sum())
        w[over] = cap
        free = (w > 0) & (w < cap - 1e-12)
        if not free.any():
            break
        w[free] += excess * w[free] / w[free].sum()
    out: np.ndarray = w
    return out


def benchmark_weights(md: MarketData, i: int) -> np.ndarray:
    mem = md.member[i]
    cap = np.where(mem, np.nan_to_num(md.shrout[i]) * np.nan_to_num(md.prc[i]), 0.0)
    out: np.ndarray = cap / cap.sum() if cap.sum() > 0 else cap
    return out


@dataclass
class RiskModel:
    """One-factor model on up to a year of trailing returns: var(a) = vm (a.beta)^2 + sum a^2 ve."""

    names: np.ndarray
    vm: float
    beta: np.ndarray
    ve: np.ndarray

    def te_bps(self, active: np.ndarray) -> float:
        a = active[self.names]
        var = self.vm * float(a @ self.beta) ** 2 + float((a * a) @ self.ve)
        return math.sqrt(max(var, 0.0) * TRADING_DAYS) * 1e4


def risk_model(md: MarketData, i: int, names: np.ndarray) -> RiskModel | None:
    r = np.nan_to_num(_window(md, i, TRADING_DAYS, 0)[:, names], nan=0.0)
    if r.shape[0] < 10:
        return None
    b = benchmark_weights(md, i)[names]
    m = r @ (b / b.sum()) if b.sum() > 0 else r.mean(axis=1)
    vm = float(m.var(ddof=1))
    beta = (r - r.mean(0)).T @ (m - m.mean()) / max((len(m) - 1) * vm, 1e-18)
    ve = (r - np.outer(m, beta)).var(axis=0, ddof=1)
    return RiskModel(names, vm, beta, ve)


def tracking_error(md: MarketData, i: int, active: np.ndarray, names: np.ndarray) -> float:
    """Annualised ex-ante tracking error (bps) of ``active`` weights over ``names``."""
    rm = risk_model(md, i, names)
    return rm.te_bps(active) if rm is not None else 0.0


def build(md: MarketData, i: int, book: BookConfig, universe: np.ndarray) -> Built:
    _, lookback, skip, *_ = book.defaults()
    assert book.signal is not None  # noqa: S101 - validated by BookConfig
    s, short = signal(md, i, book.signal, lookback, skip)
    z = zscore(s, universe)
    flags = ["SHORT_HISTORY"] if short else []
    has = np.isfinite(z)
    w = np.zeros(md.N)
    if has.sum() < 5:
        flags.append("NO_SIGNAL")
        if book.construction == "tilt":  # hold the benchmark until there is a signal
            b = np.where(universe, benchmark_weights(md, i), 0.0)
            w = cap_and_redistribute(b, book.max_weight, 1.0)
        return Built(w, flags, {"names": float(has.sum())})
    mcap = np.where(universe, np.nan_to_num(md.shrout[i]) * np.nan_to_num(md.prc[i]), 0.0)
    if book.construction == "tilt":
        bench = benchmark_weights(md, i)
        base = np.where(universe, bench, 0.0)
        zz = np.where(has, z, 0.0)

        def tilted(lam: float) -> np.ndarray:
            return cap_and_redistribute(base * np.exp(lam * zz), book.max_weight, 1.0)

        rm = risk_model(md, i, np.flatnonzero(universe | (bench > 0)))
        if rm is None:
            flags.append("NO_RISK_MODEL")
            return Built(tilted(0.0), flags, {"names": float(has.sum())})
        lo, hi = 0.0, 8.0
        if rm.te_bps(tilted(0.0) - bench) >= book.te_target_bps:
            lam = 0.0
        else:
            for _ in range(40):
                mid = (lo + hi) / 2
                if rm.te_bps(tilted(mid) - bench) < book.te_target_bps:
                    lo = mid
                else:
                    hi = mid
            lam = lo
        w = tilted(lam)
        te = rm.te_bps(w - bench)
        return Built(w, flags, {"lambda": lam, "te_bps": te, "names": float(has.sum())})
    order = np.argsort(np.where(has, z, np.nan))  # ascending, NaN last
    ranked = order[: int(has.sum())]
    k = max(1, int(math.floor(len(ranked) * book.quantile)))
    top, bottom = ranked[-k:], ranked[:k]

    def leg(idx: np.ndarray, gross: float) -> np.ndarray:
        x = np.zeros(md.N)
        x[idx] = mcap[idx] if book.weighting == "cap" else 1.0
        return cap_and_redistribute(x, book.max_weight, gross) if gross > 0 else x * 0

    w = leg(top, book.gross_long)
    if book.construction == "long_short":
        w = w - leg(bottom, book.gross_short)
    return Built(
        w, flags, {"names": float(has.sum()), "long": float(k), "short": float(k if book.gross_short else 0)}
    )
