"""Signals and portfolio construction for signal books (simp/strategies/books).

Everything here reads market data up to the decision session ``i`` only (callers run
``md.guard(i)`` first). Signals are cross-sectional over the book's universe:

* ``reversal``  minus the total return over the last ``lookback`` sessions (default 5)
* ``momentum``  total return from ``lookback`` to ``skip`` sessions ago (default 12-1 months)
* ``low_vol``   minus the volatility of daily returns over ``lookback`` sessions (default 252)
* ``high_52w``  total-return level now over its highest level in the last ``lookback`` sessions
                (default 252; 1.0 at a new high), the 52-week-high anchor
* ``low_beta``  minus the beta to the cap-weighted S&P over ``lookback`` sessions (default 252),
                betting against beta
* ``residual_mom``  stock-specific momentum: the return left after taking out beta x the S&P,
                summed from ``lookback`` to ``skip`` sessions ago (default 6-1 months) and divided
                by its own volatility, so a steady idiosyncratic trend outranks a noisy one
* ``smooth_mom``  "frog in the pan": momentum (6-1 months) plus how gradually it came, z(return)
                minus z(information discreteness), where discreteness = sign(return) x (share of
                down days − share of up days); trends made of many small moves score higher
* ``anti_lottery``  minus the mean of the 5 largest daily returns over ``lookback`` sessions
                (default 21): names that just had jackpot days tend to be overpriced
* ``buyback``   minus net share issuance over ``lookback`` sessions (default 126): the log
                change in shares outstanding net of splits, so a falling share count scores high
* ``volume_premium``  log of the last 21 sessions' mean volume over the mean of the
                ``lookback`` − 21 sessions before (default 126): unusual attention precedes gains
* ``low_downside_beta``  minus the beta to the S&P on the sessions the S&P fell, over
                ``lookback`` sessions (default 126)

A name needs at least ``min(lookback, 20)`` returns in the window; with less history (the start
of a run) the signal uses what there is, and the book is flagged SHORT_HISTORY.

Construction turns z-scores into signed weights (fractions of NAV):

* ``tilt``       benchmark weight x exp(lambda z), long-only, renormalised and capped at
                 ``max_weight``; lambda is set by bisection so the ex-ante tracking error against
                 the S&P (one-factor risk model from trailing returns) is ``te_target_bps``
* ``top``        the top ``quantile`` by z, cap- or equal-weighted, scaled to ``gross_long``
* ``long_short`` long the top and short the bottom ``quantile``, each leg cap- or
                 equal-weighted and scaled to ``gross_long`` / ``gross_short``

With ``sector_neutral`` the same three constructions run inside each sector (SIC-based, from
simp/data/sectors.py): z-scores are taken within the sector, and every sector is sized to its S&P
weight B_s in the book's universe: ``tilt`` renormalises each sector to B_s, ``top`` holds
gross_long x B_s, ``long_short`` gross_long x B_s long and gross_short x B_s short. Net sector
weights then equal the index's (up to position caps), so active return is stock selection.
A sector with fewer than 3 scored names holds its benchmark weights (flag SECTOR_NO_SIGNAL).
Sector codes are the latest CRSP SIC per name, not point-in-time.
"""

from __future__ import annotations

import math
import warnings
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
    elif kind == "high_52w":
        level = np.cumprod(1 + np.nan_to_num(r, nan=0.0), axis=0)
        s = level[-1] / np.maximum(level.max(axis=0), 1.0) if r.shape[0] else np.full(md.N, np.nan)
    elif kind == "low_beta":
        s = -betas(md, i, r)
    elif kind == "residual_mom":
        s = residual_trend(md, i, r)
    elif kind == "smooth_mom":
        with np.errstate(invalid="ignore", divide="ignore"):
            cum = np.nanprod(1 + np.nan_to_num(r, nan=0.0), axis=0) - 1
            n = np.maximum(n_ok, 1)
            disc = np.sign(cum) * ((r < 0).sum(axis=0) - (r > 0).sum(axis=0)) / n
        s = _std(cum) - _std(disc)
    elif kind == "anti_lottery":
        rr = np.where(np.isfinite(r), r, -np.inf)
        top = np.sort(rr, axis=0)[-5:] if r.shape[0] >= 5 else np.full((1, md.N), np.nan)
        with np.errstate(invalid="ignore"):
            s = -top.mean(axis=0)
        s = np.where(np.isfinite(s) & (n_ok >= 5), s, np.nan)
    elif kind == "buyback":
        s = -issuance(md, i, lookback)
    elif kind == "volume_premium":
        s = abnormal_volume(md, i, lookback)
    elif kind == "low_downside_beta":
        s = -betas(md, i, r, down_only=True)
    else:
        with np.errstate(invalid="ignore"):
            cum = np.nanprod(1 + np.nan_to_num(r, nan=0.0), axis=0) - 1
        s = -cum if kind == "reversal" else cum
    s = np.where(n_ok >= need, s, np.nan)
    return s, short


def _std(x: np.ndarray) -> np.ndarray:
    """Standardise over the names that have a value (for combining two raw signals)."""
    ok = np.isfinite(x)
    if ok.sum() < 3 or x[ok].std() == 0:
        return np.where(ok, 0.0, np.nan)
    return np.where(ok, (x - x[ok].mean()) / x[ok].std(), np.nan)


def residual_trend(md: MarketData, i: int, r: np.ndarray) -> np.ndarray:
    """Sum of returns net of beta x the S&P over the window, over its volatility (a t-stat)."""
    if r.shape[0] < 3:
        return np.full(md.N, np.nan)
    x = np.nan_to_num(r, nan=0.0)
    m = x @ benchmark_weights(md, i)
    e = x - np.outer(m, np.nan_to_num(betas(md, i, r)))
    sd = e.std(axis=0, ddof=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        out: np.ndarray = np.where(sd > 0, e.sum(axis=0) / (sd * math.sqrt(len(e))), np.nan)
    return out


def issuance(md: MarketData, i: int, lookback: int) -> np.ndarray:
    """Log change in shares outstanding over the last ``lookback`` sessions, net of splits (CRSP
    split factors from the corporate actions). Share counts, not market cap, so a spin-off (which
    cuts the cap but not the shares) does not look like a buyback."""
    lo = max(0, i - lookback)
    if i - lo < 5:
        return np.full(md.N, np.nan)
    split = np.zeros(md.N)
    for a in md.actions:
        if a.kind == "FS" and lo < a.ex_i <= i and a.factor > 0:
            split[a.j] += math.log(a.factor)
    s0, s1 = md.shrout[lo], md.shrout[i]
    with np.errstate(invalid="ignore", divide="ignore"):
        out: np.ndarray = np.log(s1 / s0) - split
    return np.where(np.isfinite(out) & (s0 > 0) & (s1 > 0), out, np.nan)


def abnormal_volume(md: MarketData, i: int, lookback: int, recent: int = 21) -> np.ndarray:
    """log(mean volume over the last ``recent`` sessions / mean over the sessions before, back
    to ``lookback``)."""
    lo = max(0, i + 1 - lookback)
    mid = i + 1 - recent
    if mid - lo < recent:
        return np.full(md.N, np.nan)
    with np.errstate(invalid="ignore", divide="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # names with no volume in a window
        a = np.nanmean(md.volume[mid : i + 1], axis=0)
        b = np.nanmean(md.volume[lo:mid], axis=0)
        out: np.ndarray = np.log(a / b)
    return np.where(np.isfinite(out), out, np.nan)


def zscore(s: np.ndarray, universe: np.ndarray) -> np.ndarray:
    z = np.full(len(s), np.nan)
    ok = universe & np.isfinite(s)
    if ok.sum() < 3:
        return z
    x = s[ok]
    sd = x.std()
    z[ok] = np.clip((x - x.mean()) / sd, -3, 3) if sd > 0 else 0.0
    return z


def betas(md: MarketData, i: int, r: np.ndarray, down_only: bool = False) -> np.ndarray:
    """Beta of each name to the cap-weighted index (weights at ``i``) over the return window ``r``;
    ``down_only``: on the sessions the index fell (downside beta)."""
    if r.shape[0] < 3:
        return np.full(md.N, np.nan)
    x = np.nan_to_num(r, nan=0.0)
    b = benchmark_weights(md, i)
    m = x @ b
    if down_only:
        x, m = x[m < 0], m[m < 0]
        if len(m) < 3:
            return np.full(md.N, np.nan)
    vm = float(m.var(ddof=1))
    if vm <= 0:
        return np.full(md.N, np.nan)
    out: np.ndarray = (x - x.mean(0)).T @ (m - m.mean()) / ((len(m) - 1) * vm)
    return out


def zscore_within(s: np.ndarray, universe: np.ndarray, groups: np.ndarray) -> np.ndarray:
    """z-scores taken separately inside each group (sector); NaN where a group has < 3 names."""
    z = np.full(len(s), np.nan)
    for g in np.unique(groups[universe]):
        zg = zscore(s, universe & (groups == g))
        z = np.where(np.isfinite(zg), zg, z)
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
    if book.sector_neutral:
        return build_sector_neutral(md, i, book, universe, s, short)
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


def sector_codes(md: MarketData) -> tuple[np.ndarray, list[str]]:
    from simp.data.sectors import UNKNOWN

    names = sorted(set(md.sector)) if md.sector else [UNKNOWN]
    idx = {n: k for k, n in enumerate(names)}
    codes = np.array([idx[x] for x in md.sector], int) if md.sector else np.zeros(md.N, int)
    return codes, names


def build_sector_neutral(
    md: MarketData, i: int, book: BookConfig, universe: np.ndarray, s: np.ndarray, short: bool
) -> Built:
    """``tilt`` / ``top`` / ``long_short`` inside each sector, each sector sized to its S&P weight."""
    from simp.data.sectors import UNKNOWN

    sec, names = sector_codes(md)
    flags = ["SHORT_HISTORY"] if short else []
    if names == [UNKNOWN]:
        flags.append("NO_SECTORS")  # one bucket: same as the plain construction, renormalised
    bench = benchmark_weights(md, i)
    base = np.where(universe, bench, 0.0)
    if base.sum() <= 0:
        return Built(np.zeros(md.N), [*flags, "NO_SIGNAL"], {"names": 0.0})
    base = base / base.sum()
    z = zscore_within(s, universe, sec)
    has = np.isfinite(z)
    mcap = np.where(universe, np.nan_to_num(md.shrout[i]) * np.nan_to_num(md.prc[i]), 0.0)
    groups = [g for g in np.unique(sec[universe]) if base[sec == g].sum() > 0]
    net = 1.0 if book.construction == "tilt" else book.gross_long - book.gross_short
    k_long = k_short = 0

    def fallback(m: np.ndarray, b_s: float) -> np.ndarray:
        """A sector with no signal holds its benchmark weights at the book's net exposure."""
        if "SECTOR_NO_SIGNAL" not in flags:
            flags.append("SECTOR_NO_SIGNAL")
        return (
            cap_and_redistribute(np.where(m, base, 0.0), book.max_weight, b_s * net)
            if net > 0
            else np.zeros(md.N)
        )

    def weights(lam: float) -> np.ndarray:
        nonlocal k_long, k_short
        w = np.zeros(md.N)
        k_long = k_short = 0
        for g in groups:
            m = universe & (sec == g)
            b_s = float(base[m].sum())
            scored = m & has
            if scored.sum() < 3:
                w += fallback(m, b_s)
                continue
            if book.construction == "tilt":
                zz = np.where(scored, z, 0.0)
                w += cap_and_redistribute(np.where(m, base, 0.0) * np.exp(lam * zz), book.max_weight, b_s)
                continue
            idx = np.flatnonzero(scored)
            ranked = idx[np.argsort(z[idx])]  # ascending
            k = max(1, int(math.floor(len(ranked) * book.quantile)))
            for leg, gross, sign in (
                (ranked[-k:], book.gross_long, 1.0),
                (ranked[:k], book.gross_short, -1.0),
            ):
                if gross <= 0 or (sign < 0 and book.construction != "long_short"):
                    continue
                x = np.zeros(md.N)
                x[leg] = mcap[leg] if book.weighting == "cap" else 1.0
                w += sign * cap_and_redistribute(x, book.max_weight, gross * b_s)
            k_long += k
            k_short += k if book.construction == "long_short" else 0
        return w

    def sector_gap_bps(w: np.ndarray) -> float:
        return (
            max(
                (abs(float(w[sec == g].sum()) - net * float(base[sec == g].sum())) for g in groups),
                default=0.0,
            )
            * 1e4
        )

    info: dict[str, float] = {"names": float(has.sum()), "sectors": float(len(groups))}
    if book.construction != "tilt":
        w = weights(0.0)
        info.update(long=float(k_long), short=float(k_short), sector_gap_bps=sector_gap_bps(w))
        return Built(w, flags, info)
    rm = risk_model(md, i, np.flatnonzero(universe | (bench > 0)))
    if rm is None:
        w = weights(0.0)
        return Built(w, [*flags, "NO_RISK_MODEL"], {**info, "sector_gap_bps": sector_gap_bps(w)})
    lo, hi = 0.0, 8.0
    if rm.te_bps(weights(0.0) - bench) >= book.te_target_bps:
        lam = 0.0
    else:
        for _ in range(40):
            mid = (lo + hi) / 2
            if rm.te_bps(weights(mid) - bench) < book.te_target_bps:
                lo = mid
            else:
                hi = mid
        lam = lo
    w = weights(lam)
    info.update(**{"lambda": lam, "te_bps": rm.te_bps(w - bench), "sector_gap_bps": sector_gap_bps(w)})
    return Built(w, flags, info)
