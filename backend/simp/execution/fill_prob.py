r"""Probability of fill for passive child orders (docs/fill-probability.md, Phases 0-2).

Phase 0: what is predicted
--------------------------
A *posting* is a limit order of ``qty`` shares on side s (+1 buy, -1 sell) resting at book level L
(1 = joins the same-side best quote, 2 = one level behind it, ... 5) from second ``t`` of the
session, for at most ``horizon_s`` seconds. Midpoint pegs on dark venues are postings with
``dark=True``. For each posting a model gives

  p_full   P(the whole posting fills within the horizon)
  p_any    P(at least one share fills within the horizon)
  e_frac   E[filled fraction within the horizon]   (partial fills)

and draws one outcome (filled quantity and time of the last fill) for the simulator. The default
horizon, 60 s, is the horizon of BMLL's ``FillProbability`` metric, so the empirical model never
extrapolates in time unless asked to.

Models (``RunConfig.fill.model``)
---------------------------------
always          every posting fills in full at once (SIMP before fill models). The executor keeps
                its original code path, so runs and replay hashes are unchanged.
bmll_empirical  Level 1. p60 = BMLL daily ``FillProbability|{Bid,Ask}{L}`` for the name and day.
                Constant hazard h = -ln(1 - p60) / 60, scaled through the day by the execution
                rate on that side (30-minute BMLL buckets, else SIMP's volume curve):
                p(tau) = 1 - exp(-h r(t) tau). Size-agnostic and all-or-nothing.
queue           Level 2, a queue-depletion model.
                  executions against our side: compound Poisson, exponential sizes with mean s_bar,
                  so V(tau) ~ Gamma(k = lambda tau / (2 s_bar), scale = 2 s_bar)
                  queue ahead:   Q = theta * depth_L, depth_L = shares on the best L levels of our
                                 side (BMLL TWALiquidityAroundBBO, time-of-day shaped by the 30M
                                 buckets); theta also absorbs cancellations ahead of the order
                  trade-through: the far quote reaches our price (a mid move of one spread plus L-1
                                 ticks); P_tt = 2 Phi(-d / (psi sigma sqrt(tau))) (reflection principle)
                  p_full = 1 - (1 - P_tt)(1 - P[V >= Q + qty]),  p_any = 1 - (1 - P_tt)(1 - P[V > Q])
                Calibration per (session, name, side, level) against BMLL's FillProbability p60 for
                an average inserted order (InsertVolume / InsertCount):
                  1. psi (1 unless needed) scales the mid volatility so that trade-through explains
                     at most ``TT_MAX_SHARE`` of p60: a Brownian mid at 1-second scale moves more
                     than real quotes do, so it alone could exceed BMLL's number;
                  2. theta solves p_full(60 s) = p60 (bisection; it always has a solution after 1).
                The model then adds what Level 1 cannot: size, horizon and time-of-day dependence.
                In simulation the trade-through channel is read off the realised mid path (the
                distance scaled by 1/psi), so passive fills cluster where the price moved through
                the order, which is adverse selection, and it shows up in the markouts.
surface         Phase 3. A Lab-trained table (research/fill_model notebook 03, registered with
                ``simp data register-fill-surface``; the run pins its sha256 in ``fill.surface``) of P(full fill)
                and P(any fill) by 1 / 10 / 60 / 300 s over a grid of inputs SIMP supplies from BMLL's daily and
                30-minute metrics: side, level, size (and size / mean inserted size), queue ahead (same price, or
                everything ahead = depth on the best L levels), queue in minutes of flow, spread in ticks,
                expected executions per minute on the order's side, half hour, price, BMLL's naive
                FillProbability. Interpolated, horizon by piecewise-constant hazard between the knots.
dark postings   all models: no queue; contra-side dark volume at half the name's dark rate
                (dark share x continuous volume) arrives as compound Poisson; P[V_dark >= qty].

What BMLL's FillProbability measures (checked on L3 in the Data Lab, research/fill_model, 2026-11-19)
  * It is the *naive* rate: the share of orders placed at that level that completely filled within 60 s,
    with cancelled orders counted as misses (mean absolute error 0.016 against our naive rate over 320
    ticker-day-side-level cells; 0.20 against the rate for an order that stays). SIMP's postings never cancel,
    so with ``fill.fp_definition = "naive"`` (default) it is converted to the stays rate by a per-level factor
    measured on the pilot (Kaplan-Meier stays rate / BMLL rate, 8 names x 4 days): ``STAY_UPLIFT``, capped at
    ``STAY_CAP`` and flagged FP_NAIVE_UPLIFT. ``"stays"`` uses BMLL's number as it is (the Phase 1 reading).
  * Values above 1.5 are read as percentages.
  * TWALiquidityAroundBBO|{Bid,Ask}{L}LevelsShares is read as cumulative over the best L levels; BMLL's own
    L3 ``size_ahead`` also counts the better levels (it equals our same-price queue at level 1 exactly).
  * ExecutedVolume|Bid is the volume of resting bids that executed (passive buys), so a passive
    buy is depleted by ExecutedVolume|Bid; it is spread over the 23,400 s continuous session.
Same-day BMLL values describe the market the order is simulated in (as T2 uses the same day's
prints); a day without values carries the last available day forward (up to 20 sessions), then
falls back to priors and flags the posting.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import numpy as np

if TYPE_CHECKING:
    from simp.config.run_config import FillModelParams
    from simp.data.market import FillInputs, MarketData
    from simp.execution.intraday import IntradayService

VERSION = "fill-v1"
SESSION_S = 23_400.0
BUCKET_S = 1_800.0
N_BUCKETS = 13
TICK = 0.01
BMLL_HORIZON_S = 60.0
THETA_LO, THETA_HI = 1e-3, 1e3
TT_MAX_SHARE = 0.5  # trade-through may explain at most half of BMLL's fill probability
# Level-1 priors when a name/day has no BMLL fill data (flagged NO_BMLL_FILL_DATA); already stays rates
PRIOR_P60 = (0.30, 0.15, 0.08, 0.05, 0.03)
# BMLL FillProbability (naive: cancels count as misses) -> P(full fill within 60 s | the order stays), by level.
# Pilot, 2026-11-19: mean Kaplan-Meier stays rate / mean BMLL rate over 8 names x 4 days x 2 sides
# (L1 0.441/0.108, L2 0.306/0.048, L3 0.211/0.034, L4 0.147/0.024, L5 0.107/0.019).
STAY_UPLIFT = (4.1, 6.4, 6.2, 6.1, 5.6)
STAY_CAP = 0.98


def stay_p60(fp: float, level: int, definition: str) -> tuple[float, tuple[str, ...]]:
    """BMLL's 60 s FillProbability as the probability for a posting that stays (see module notes)."""
    if definition != "naive" or not math.isfinite(fp):
        return fp, ()
    return min(fp * STAY_UPLIFT[min(max(level, 1), 5) - 1], STAY_CAP), ("FP_NAIVE_UPLIFT",)


# --------------------------------------------------------------------------- special functions
def _norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def gamma_q(a: float, x: float) -> float:
    """Regularised upper incomplete gamma Q(a, x) = P[Gamma(a, 1) >= x]."""
    if x <= 0.0:
        return 1.0
    if a <= 0.0:
        return 0.0
    if a > 200.0:  # Wilson-Hilferty: accurate to ~1e-4 here and much faster than the series
        z = ((x / a) ** (1.0 / 3.0) - (1.0 - 1.0 / (9.0 * a))) / math.sqrt(1.0 / (9.0 * a))
        return 1.0 - _norm_cdf(z)
    gln = math.lgamma(a)
    if x < a + 1.0:  # series for P(a, x)
        ap, s, d = a, 1.0 / a, 1.0 / a
        for _ in range(1000):
            ap += 1.0
            d *= x / ap
            s += d
            if abs(d) < abs(s) * 1e-12:
                break
        return max(0.0, 1.0 - s * math.exp(-x + a * math.log(x) - gln))
    # continued fraction for Q(a, x) (modified Lentz)
    b = x + 1.0 - a
    c = 1.0 / 1e-300
    d = 1.0 / b
    h = d
    for n in range(1, 1000):
        an = -n * (n - a)
        b += 2.0
        d = an * d + b
        d = 1e-300 if abs(d) < 1e-300 else d
        c = b + an / c
        c = 1e-300 if abs(c) < 1e-300 else c
        d = 1.0 / d
        de = d * c
        h *= de
        if abs(de - 1.0) < 1e-12:
            break
    return min(1.0, math.exp(-x + a * math.log(x) - gln) * h)


def _excess(k: float, scale: float, c: float) -> float:
    """E[(V - c)^+] for V ~ Gamma(k, scale)."""
    if k <= 0:
        return 0.0
    if c <= 0:
        return k * scale - c
    return k * scale * gamma_q(k + 1.0, c / scale) - c * gamma_q(k, c / scale)


def trade_through_prob(d_px: float, sigma_px_per_sqrt_s: float, tau_s: float) -> float:
    """P(an arithmetic Brownian mid moves by at least d_px in our favour-to-fill direction within tau)."""
    if d_px <= 0:
        return 1.0
    sd = sigma_px_per_sqrt_s * math.sqrt(max(tau_s, 0.0))
    if sd <= 0:
        return 0.0
    return min(1.0, 2.0 * _norm_cdf(-d_px / sd))


def queue_probs(
    lam: float, s_bar: float, q_ahead: float, qty: float, tau: float, p_tt: float
) -> tuple[float, float, float, float, float]:
    """(p_full, p_any, e_frac, k, scale) of the queue model for one posting."""
    mean = max(lam, 0.0) * tau
    scale = 2.0 * max(s_bar, 1.0)
    k = mean / scale
    pq_full = gamma_q(k, (q_ahead + qty) / scale) if k > 0 else 0.0
    pq_any = gamma_q(k, max(q_ahead, 1e-9) / scale) if k > 0 else 0.0
    ef = (_excess(k, scale, q_ahead) - _excess(k, scale, q_ahead + qty)) / qty if qty > 0 and k > 0 else 0.0
    ef = min(max(ef, 0.0), 1.0)
    keep = 1.0 - p_tt
    return 1.0 - keep * (1.0 - pq_full), 1.0 - keep * (1.0 - pq_any), p_tt + keep * ef, k, scale


# --------------------------------------------------------------------------- inputs
@dataclass(frozen=True)
class Posting:
    i: int
    j: int
    side: int  # +1 buy, -1 sell
    qty: float
    second: float  # seconds after 09:30
    horizon_s: float
    level: int = 1
    dark: bool = False


@dataclass
class FillEstimate:
    p_full: float
    p_any: float
    e_frac: float
    source: str
    queue_ahead: float = 0.0
    theta: float | None = None
    p_trade_through: float = 0.0
    flags: tuple[str, ...] = ()
    # for sampling
    k: float = 0.0
    scale: float = 1.0
    hazard: float = 0.0
    d_px: float = 0.0
    knots: dict[str, float] | None = None  # surface model: outputs at the posting, for sampling

    def as_json(self) -> dict[str, object]:
        out: dict[str, object] = {
            "p_full": round(self.p_full, 6),
            "p_any": round(self.p_any, 6),
            "e_frac": round(self.e_frac, 6),
            "source": self.source,
        }
        if self.theta is not None:
            out["theta"] = round(self.theta, 6)
        if self.queue_ahead:
            out["queue_ahead"] = round(self.queue_ahead, 1)
        if self.p_trade_through:
            out["p_trade_through"] = round(self.p_trade_through, 6)
        if self.flags:
            out["flags"] = list(self.flags)
        return out


@dataclass
class Outcome:
    filled: float
    seconds: float  # time of the last fill after posting (horizon if nothing filled)
    how: str  # QUEUE | TRADE_THROUGH | HAZARD | DARK | NONE


class FillModel(Protocol):
    name: str

    def estimate(self, p: Posting) -> FillEstimate: ...

    def sample(self, p: Posting, est: FillEstimate, rng: np.random.Generator) -> Outcome: ...


# --------------------------------------------------------------------------- shared state
def _f(x: object, default: float) -> float:
    v = float(x)  # type: ignore[arg-type]
    return v if math.isfinite(v) and v > 0 else default


class _Base:
    name = "base"

    def __init__(self, md: MarketData, intra: IntradayService, params: FillModelParams) -> None:
        from simp.data.synthetic.generator import VOLUME_CURVE

        self.md, self.intra, self.params = md, intra, params
        self.fi: FillInputs | None = md.fill
        self.curve = np.asarray(VOLUME_CURVE, dtype=float)
        from simp.data.market import VENUES

        self._dark_k = VENUES.index("DARK")

    # -- per (i, j, side) day inputs
    def _price(self, i: int, j: int) -> float:
        p = float(self.md.prc[i, j])
        return p if math.isfinite(p) and p > 0 else _f(self.md.vwap[i, j], 50.0)

    def _cont_volume(self, i: int, j: int) -> float:
        v = float(np.nan_to_num(self.md.volume[i, j], nan=0.0)) - float(np.nan_to_num(self.md.auc_vol[i, j]))
        if v <= 0:
            v = _f(self.md.adv20[i, j], 1e6) * 0.85
        return v

    def spread_px(self, i: int, j: int) -> float:
        return max(float(np.nan_to_num(self.md.spread_bps[i, j], nan=5.0)) * self._price(i, j) / 1e4, TICK)

    def sigma_px(self, i: int, j: int) -> float:
        """Mid volatility in USD per sqrt(second)."""
        s = _f(self.md.vol_intraday[i, j], 0.015)
        return s * self._price(i, j) / math.sqrt(SESSION_S)

    def rate_ratio(self, i: int, j: int, side_k: int, second: float) -> float:
        """Execution rate at ``second`` relative to the day's average (mean 1 over the session)."""
        b = min(max(int(second // BUCKET_S), 0), N_BUCKETS - 1)
        if self.fi is not None and i in self.fi.book:
            row = self.fi.book[i][j, :, side_k]
            tot = float(np.nansum(row))
            if tot > 0 and math.isfinite(float(row[b])):
                return float(row[b]) / (tot / N_BUCKETS)
        m = min(max(int(second // 60), 0), len(self.curve) - 1)
        return float(self.curve[m] * len(self.curve))

    def depth_ratio(self, i: int, j: int, side_k: int, second: float) -> float:
        if self.fi is None or i not in self.fi.book:
            return 1.0
        b = min(max(int(second // BUCKET_S), 0), N_BUCKETS - 1)
        row = self.fi.book[i][j, :, 2 + side_k]
        mean = float(np.nanmean(row)) if np.isfinite(row).any() else float("nan")
        v = float(row[b])
        return v / mean if math.isfinite(v) and math.isfinite(mean) and mean > 0 else 1.0

    def dark_estimate(self, p: Posting) -> FillEstimate:
        i, j = p.i, p.j
        share = float(self.md.venue_share[j, self._dark_k])
        lam = 0.5 * share * self._cont_volume(i, j) / SESSION_S * self.rate_ratio(i, j, 0, p.second)
        s_bar = self._exec_size(i, j, 0 if p.side > 0 else 1)
        pf, pa, ef, k, scale = queue_probs(lam, s_bar, 0.0, p.qty, p.horizon_s, 0.0)
        return FillEstimate(pf, pa, ef, "DARK_VOLUME", k=k, scale=scale)

    def _exec_size(self, i: int, j: int, sk: int) -> float:
        if self.fi is not None:
            v, c = float(self.fi.exec_vol[i, j, sk]), float(self.fi.exec_cnt[i, j, sk])
            if math.isfinite(v) and math.isfinite(c) and c > 0 and v > 0:
                return v / c
        return 100.0

    def sample_queue(self, p: Posting, est: FillEstimate, rng: np.random.Generator) -> Outcome:
        """Shared sampler: trade-through on the realised mid path, else a Gamma execution draw."""
        if not p.dark and self.params.trade_through and est.d_px > 0:
            t0 = p.second
            m0 = self.intra.mid_at_seconds(p.i, p.j, t0)
            step = 5.0
            t = step
            while t <= p.horizon_s + 1e-9:
                m = self.intra.mid_at_seconds(p.i, p.j, min(t0 + t, SESSION_S))
                if p.side * (m - m0) <= -est.d_px:
                    return Outcome(p.qty, t, "TRADE_THROUGH")
                t += step
        v = float(rng.gamma(est.k, est.scale)) if est.k > 0 else 0.0
        filled = min(max(v - est.queue_ahead, 0.0), p.qty)
        filled = float(math.floor(filled))
        if filled <= 0:
            return Outcome(0.0, p.horizon_s, "NONE")
        need = est.queue_ahead + filled
        return Outcome(filled, p.horizon_s * min(1.0, need / v), "DARK" if p.dark else "QUEUE")


# --------------------------------------------------------------------------- Level 1
class EmpiricalFillModel(_Base):
    name = "bmll_empirical"

    def estimate(self, p: Posting) -> FillEstimate:
        if p.dark:
            return self.dark_estimate(p)
        sk = 0 if p.side > 0 else 1
        lv = min(max(p.level, 1), 5) - 1
        flags: tuple[str, ...] = ()
        p60 = float(self.fi.fp[p.i, p.j, sk, lv]) if self.fi is not None else float("nan")
        if not math.isfinite(p60):
            p60, flags = PRIOR_P60[lv], ("NO_BMLL_FILL_DATA",)
        else:
            p60, flags = stay_p60(p60, lv + 1, self.params.fp_definition)
            if self.fi is not None and not self.fi.day_ok[p.i, p.j]:
                flags = (*flags, "FILL_DATA_CARRIED")
        p60 = min(max(p60, 1e-6), 1 - 1e-6)
        h = -math.log(1 - p60) / BMLL_HORIZON_S * self.rate_ratio(p.i, p.j, sk, p.second)
        pf = 1 - math.exp(-h * p.horizon_s)
        return FillEstimate(pf, pf, pf, "BMLL_FP60", flags=flags, hazard=h)

    def sample(self, p: Posting, est: FillEstimate, rng: np.random.Generator) -> Outcome:
        if p.dark:
            return self.sample_queue(p, est, rng)
        u = float(rng.random())
        if u >= est.p_full or est.hazard <= 0:
            return Outcome(0.0, p.horizon_s, "NONE")
        # time of fill: exponential conditional on falling inside the horizon (u < p_full)
        t = -math.log(1 - u) / est.hazard
        return Outcome(float(p.qty), min(t, p.horizon_s), "HAZARD")


# --------------------------------------------------------------------------- Level 2
class QueueFillModel(_Base):
    name = "queue"

    def __init__(self, md: MarketData, intra: IntradayService, params: FillModelParams) -> None:
        super().__init__(md, intra, params)
        self._cal: dict[tuple[int, int, int, int], tuple[float, float, tuple[str, ...]]] = {}

    def day_inputs(self, i: int, j: int, sk: int, level: int) -> dict[str, float]:
        """Day-average queue-model inputs for one side and level, with priors where data is missing."""
        fi = self.fi
        adv = _f(self.md.adv20[i, j], self._cont_volume(i, j))
        lit_share = 1.0 - float(self.md.venue_share[j, self._dark_k])
        out = {
            "depth": max(100.0, 4e-4 * adv) * level,
            "lam": 0.5 * lit_share * self._cont_volume(i, j) / SESSION_S,
            "s_bar": 100.0,
            "q_ins": 200.0,
            "p60": float("nan"),
            "prior": 1.0,
        }
        if fi is None:
            return out
        d = float(fi.depth[i, j, sk, level - 1])
        ev, ec = float(fi.exec_vol[i, j, sk]), float(fi.exec_cnt[i, j, sk])
        iv, ic = float(fi.ins_vol[i, j, sk]), float(fi.ins_cnt[i, j, sk])
        if math.isfinite(d) and d > 0:
            out["depth"], out["prior"] = d, 0.0
        if math.isfinite(ev) and ev > 0:
            out["lam"] = ev / SESSION_S
            if math.isfinite(ec) and ec > 0:
                out["s_bar"] = ev / ec
        if math.isfinite(iv) and math.isfinite(ic) and ic > 0 and iv > 0:
            out["q_ins"] = iv / ic
        out["p60_bmll"] = float(fi.fp[i, j, sk, level - 1])
        out["p60"], _ = stay_p60(out["p60_bmll"], level, self.params.fp_definition)
        return out

    def d_px(self, i: int, j: int, level: int) -> float:
        """Mid move that brings the far quote to an order at ``level``: one spread + (L-1) ticks."""
        spread = self.spread_px(i, j)
        if self.fi is not None:
            t = float(self.fi.spread_ticks[i, j])
            if math.isfinite(t) and t > 0:
                spread = max(t, 1.0) * TICK
        return spread + (level - 1) * TICK

    def calibration(self, i: int, j: int, sk: int, level: int) -> tuple[float, float, tuple[str, ...]]:
        """(theta, psi, flags) for one session, name, side and level (cached)."""
        key = (i, j, sk, level)
        if key in self._cal:
            return self._cal[key]
        x = self.day_inputs(i, j, sk, level)
        flags: tuple[str, ...] = ("NO_BMLL_FILL_DATA",) if x["prior"] else ()
        if math.isfinite(x["p60"]) and self.params.fp_definition == "naive":
            flags = (*flags, "FP_NAIVE_UPLIFT")
        target = x["p60"]
        if not self.params.calibrate or not math.isfinite(target):
            res = (1.0, 1.0, (*flags, "UNCALIBRATED") if self.params.calibrate else flags)
            self._cal[key] = res
            return res
        target = min(max(target, 1e-4), 1 - 1e-4)
        d, sig = self.d_px(i, j, level), self.sigma_px(i, j)
        psi = 1.0
        if self.params.trade_through:
            cap = TT_MAX_SHARE * target
            if trade_through_prob(d, sig, BMLL_HORIZON_S) > cap:
                lo, hi = 1e-6, 1.0  # P_tt rises with psi
                for _ in range(60):
                    mid = 0.5 * (lo + hi)
                    if trade_through_prob(d, sig * mid, BMLL_HORIZON_S) > cap:
                        hi = mid
                    else:
                        lo = mid
                psi = lo
                flags = (*flags, "TT_SCALED")
            p_tt = trade_through_prob(d, sig * psi, BMLL_HORIZON_S)
        else:
            p_tt = 0.0

        def p_of(th: float) -> float:
            return queue_probs(x["lam"], x["s_bar"], th * x["depth"], x["q_ins"], BMLL_HORIZON_S, p_tt)[0]

        if p_of(THETA_LO) <= target:
            theta, flags = THETA_LO, (*flags, "THETA_AT_MIN")
        elif p_of(THETA_HI) >= target:
            theta, flags = THETA_HI, (*flags, "THETA_AT_MAX")
        else:
            lo, hi = math.log(THETA_LO), math.log(THETA_HI)
            for _ in range(48):
                mid = 0.5 * (lo + hi)
                if p_of(math.exp(mid)) > target:
                    lo = mid
                else:
                    hi = mid
            theta = math.exp(0.5 * (lo + hi))
        if self.fi is not None and not self.fi.day_ok[i, j]:
            flags = (*flags, "FILL_DATA_CARRIED")
        self._cal[key] = (theta, psi, flags)
        return self._cal[key]

    def estimate(self, p: Posting) -> FillEstimate:
        if p.dark:
            return self.dark_estimate(p)
        sk = 0 if p.side > 0 else 1
        level = min(max(p.level, 1), 5)
        x = self.day_inputs(p.i, p.j, sk, level)
        th, psi, flags = self.calibration(p.i, p.j, sk, level)
        lam = x["lam"] * self.rate_ratio(p.i, p.j, sk, p.second)
        qa = th * x["depth"] * self.depth_ratio(p.i, p.j, sk, p.second)
        d = self.d_px(p.i, p.j, level)
        tt = self.params.trade_through
        p_tt = trade_through_prob(d, self.sigma_px(p.i, p.j) * psi, p.horizon_s) if tt else 0.0
        pf, pa, ef, k, scale = queue_probs(lam, x["s_bar"], qa, p.qty, p.horizon_s, p_tt)
        return FillEstimate(
            pf,
            pa,
            ef,
            "QUEUE_CALIBRATED" if math.isfinite(x["p60"]) and self.params.calibrate else "QUEUE",
            queue_ahead=qa,
            theta=th,
            p_trade_through=p_tt,
            flags=flags,
            k=k,
            scale=scale,
            d_px=d / psi if tt else 0.0,  # on the realised path: same probability as sigma x psi
        )

    def sample(self, p: Posting, est: FillEstimate, rng: np.random.Generator) -> Outcome:
        return self.sample_queue(p, est, rng)


# --------------------------------------------------------------------------- Phase 3: Lab-trained surface
class SurfaceFillModel(_Base):
    name = "surface"

    def __init__(self, md: MarketData, intra: IntradayService, params: FillModelParams) -> None:
        super().__init__(md, intra, params)
        from simp.data.fill_surface import FillSurface
        from simp.data.lake.store import Lake

        if not params.surface:
            raise ValueError("fill.model = surface needs fill.surface (the run's submit step resolves it)")
        self.surface = FillSurface.load(params.surface, Lake().root)
        self._q = QueueFillModel(md, intra, params)  # its day inputs: depth, execution rate, sizes
        known = {
            "side",
            "level",
            "half_hour",
            "size0",
            "size_rel",
            "queue_ahead",
            "queue_total",
            "queue_minutes",
            "spread_ticks",
            "exec_same_60s",
            "exec_same_hh_per_min",
            "price",
            "fp_naive_60s",
        }
        unknown = [c for c in self.surface.inputs if c not in known]
        if unknown:
            raise ValueError(f"fill surface {params.surface[:12]} needs inputs SIMP cannot supply: {unknown}")

    def features(self, p: Posting) -> tuple[dict[str, object], tuple[str, ...]]:
        i, j = p.i, p.j
        sk = 0 if p.side > 0 else 1
        level = min(max(p.level, 1), 5)
        x = self._q.day_inputs(i, j, sk, level)
        dr, rr = self.depth_ratio(i, j, sk, p.second), self.rate_ratio(i, j, sk, p.second)
        depth = x["depth"] * dr
        prev = self._q.day_inputs(i, j, sk, level - 1)["depth"] * dr if level > 1 else 0.0
        per_min = x["lam"] * 60.0 * rr
        ticks = self.spread_px(i, j) / TICK
        if self.fi is not None and math.isfinite(float(self.fi.spread_ticks[i, j])):
            ticks = max(float(self.fi.spread_ticks[i, j]), 1.0)
        fp = x.get("p60_bmll", float("nan"))
        flags: tuple[str, ...] = ("NO_BMLL_FILL_DATA",) if x["prior"] else ()
        if not math.isfinite(fp):
            fp = PRIOR_P60[level - 1] / STAY_UPLIFT[level - 1]
        return {
            "side": "BID" if p.side > 0 else "ASK",
            "level": level,
            "half_hour": min(max(int(p.second // BUCKET_S), 0), N_BUCKETS - 1),
            "size0": p.qty,
            "size_rel": p.qty / max(x["q_ins"], 1.0),
            "queue_ahead": max(depth - prev, 0.0),
            "queue_total": depth,
            "queue_minutes": depth / max(per_min, 1.0),
            "spread_ticks": ticks,
            "exec_same_60s": per_min,
            "exec_same_hh_per_min": per_min,
            "price": self._price(i, j),
            "fp_naive_60s": fp,
        }, flags

    def estimate(self, p: Posting) -> FillEstimate:
        from simp.data.fill_surface import p_by

        if p.dark:
            return self.dark_estimate(p)
        f, flags = self.features(p)
        out, sflags = self.surface.lookup(f)
        pf = p_by(out, "full", p.horizon_s)
        pa = max(p_by(out, "any", p.horizon_s), pf) if any(k.startswith("p_any") for k in out) else pf
        return FillEstimate(
            pf,
            pa,
            pf + 0.5 * (pa - pf),
            "SURFACE",
            queue_ahead=float(f["queue_total"]),  # type: ignore[arg-type]
            flags=(*flags, *sflags),
            knots=out,
        )

    def sample(self, p: Posting, est: FillEstimate, rng: np.random.Generator) -> Outcome:
        from simp.data.fill_surface import time_of

        if p.dark or est.knots is None:
            return self.sample_queue(p, est, rng)
        u = float(rng.random())
        if u < est.p_full:
            return Outcome(float(p.qty), time_of(est.knots, "full", u, p.horizon_s), "SURFACE_FULL")
        if u < est.p_any:
            kind = "any" if any(k.startswith("p_any") for k in est.knots) else "full"
            filled = float(max(1, math.floor(p.qty * float(rng.uniform(0.1, 0.9)))))
            return Outcome(min(filled, p.qty), time_of(est.knots, kind, u, p.horizon_s), "SURFACE_PARTIAL")
        return Outcome(0.0, p.horizon_s, "NONE")


def make_fill_model(params: FillModelParams, md: MarketData, intra: IntradayService) -> FillModel | None:
    if params.model == "always":
        return None
    if params.model == "bmll_empirical":
        return EmpiricalFillModel(md, intra, params)
    if params.model == "surface":
        return SurfaceFillModel(md, intra, params)
    return QueueFillModel(md, intra, params)


def model_label(params: FillModelParams) -> str:
    if params.model == "surface" and params.surface:
        return f"surface@{params.surface[:12]}"
    return f"{params.model}@{VERSION}"
