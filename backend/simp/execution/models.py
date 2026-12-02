"""Execution models T0-T3 (spec: Execution models). Each fill records the model that made it.

T0  close proxy   — CRSP close, zero cost (handoff baseline)
T1  daily data    — MOC: close auction price + auction impact; algos: interval path + participation
                    impact; IS / high touch: path + half spread + square-root impact
T2  tick replay   — algo slices fill against interval prints, capped at 10% of each interval's
                    volume; aggressive slices pay the prevailing half spread; leftovers expire
T3  BMLL simulator — bmll2.simulation inside the Data Lab only (raises outside it)

Fill models (``RunConfig.fill``, simp/execution/fill_prob.py) change T1 and T2 continuous
trading only. With ``always`` (the default) the code paths below are the original ones. Otherwise
a passive posting fills with the model's probability; the spread becomes explicit (a passive fill
earns the half spread, an aggressive one pays it), and an unfilled remainder crosses the spread
when the posting's horizon ends (``unfilled: cross``) or is left to expire (``unfilled: expire``).
LOC orders fill only when the auction price is at or inside their limit.

Algo schedules (T1 and T2): VWAP follows the volume curve; TWAP spreads slices evenly in time and,
in T1, pays a per-slice impact scaled by sqrt(its participation / the order's average), so it
costs more than VWAP where the curve is thin; POV trades ``pov_rate`` of the day's continuous
volume from the window start and finishes when the order is done, or leaves the rest unfilled at
the window end. RISK_BID fills the whole order at the close off-exchange (venue OTC); its premium,
quoted by the desk before the close (simp/execution/risk_bid.py), is the commission.

Broker quality (``broker_quality = "profiles"``, simp/desk/reference.py BROKER_QUALITY): each broker
scales the modelled impact (separately for orders under and over 1% of ADV), the half spread its
slices pay when they cross, the closing-auction impact, its share of passive postings and its
dark-pool routing. With ``uniform`` (the default) every broker executes alike and only commission
differs, as in every run before profiles existed.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import time, timedelta

import numpy as np

from simp.config.run_config import CostModelParams, FillModelParams
from simp.data.market import VENUES, MarketData
from simp.desk.reference import BROKER_QUALITY, LARGE_ORDER_PCT_ADV, NEUTRAL, BrokerQuality
from simp.desk.reference import VENUES as VENUE_REF
from simp.domain.enums import (
    ChildStatus,
    ExecutionModel,
    Liquidity,
    MarketState,
    OrderType,
    Strategy,
    Tif,
    TraderStatus,
    side_sign,
)
from simp.domain.ids import IdFactory
from simp.domain.records import ChildOrder, Fill, TraderOrder
from simp.errors import ExecutionModelUnavailable
from simp.execution.fill_prob import TICK, FillModel, Posting, make_fill_model, model_label
from simp.execution.impact import arrival_is_bps, auction_impact_bps, participation_impact_bps
from simp.execution.intraday import IntradayService, minutes_from_open, ts_at
from simp.execution.learned_cost import CONTINUOUS as LEARNED_STRATEGIES
from simp.execution.learned_cost import FALLBACK_FLAG, LearnedCost
from simp.rng import component_rng

CLOSE = time(16, 0)
DEFAULT_POV = 0.10


@dataclass
class DayResult:
    children: list[ChildOrder]
    fills: list[Fill]


def _round_px(p: float, liquidity: str) -> float:
    return round(p, 4) if liquidity in (Liquidity.MIDPOINT, Liquidity.CROSS) else round(p, 2)


def _fee(venue: str, liquidity: str, qty: float) -> float:
    v = VENUE_REF.get(venue)
    if v is None:
        return 0.0
    per = {
        Liquidity.REMOVE: v.fee_remove,
        Liquidity.ADD: v.fee_add,
        Liquidity.AUCTION: v.fee_auction,
        Liquidity.MIDPOINT: v.fee_midpoint,
    }.get(Liquidity(liquidity), 0.0)
    return round(per * qty, 4)


class Executor:
    def __init__(
        self,
        md: MarketData,
        intraday: IntradayService,
        model: ExecutionModel,
        cost: CostModelParams,
        ids: IdFactory,
        run_id: str,
        seed: int,
        fill: FillModelParams | None = None,
        broker_quality: bool = False,
        snapshot: str | None = None,
    ) -> None:
        self.md, self.intra, self.model, self.cost, self.ids = md, intraday, model, cost, ids
        # a learned pre-trade cost model as T1's charged cost (simp/execution/learned_cost.py)
        self.learned: LearnedCost | None = None
        self._lc: dict[str, float] = {}
        if cost.model == "learned" and model in (ExecutionModel.T1, ExecutionModel.T2):
            if not (cost.learned_sha and snapshot):
                raise ExecutionModelUnavailable(
                    "cost.model = learned needs the model pinned (cost.learned_sha, set when the run is "
                    "submitted) and the run's lake snapshot"
                )
            self.learned = LearnedCost(cost.learned_sha, md, snapshot)
        self.broker_quality = broker_quality
        self.run_id, self.seed = run_id, seed
        self.fillp = fill or FillModelParams()
        self.fill_model: FillModel | None = (
            make_fill_model(self.fillp, md, intraday)
            if model in (ExecutionModel.T1, ExecutionModel.T2)
            else None
        )
        self.fill_label = model_label(self.fillp)
        if model == ExecutionModel.T3:
            raise ExecutionModelUnavailable(
                "T3 runs bmll2.simulation (PriceTimeExchange + HistoricalActor/HistoricalAuctionActor, "
                "AlmgrenChrissModel/KylesLambdaModel) inside the BMLL Data Lab only. Submit it with "
                "`simp lab t3-job --run <run_id>`; results are imported as fills with fill_model=T3."
            )
        if model == ExecutionModel.T2 and not intraday.synthetic and not intraday.live:
            raise ExecutionModelUnavailable(
                "T2 tick replay on live data needs BMLL Trades Plus minute bars. They are fetched "
                "automatically during the run when the API/worker has `uv` on PATH, BMLL_KEY_PATH (and "
                "BMLL_USERNAME) set and the puller at connectors/bmll_puller; otherwise pull them by hand "
                "(docs/live-data-setup.md, Trades Plus)."
            )

    # ------------------------------------------------------------------ helpers
    def _ref(self, i: int, j: int, minute: float) -> dict[str, float]:
        mid = self.intra.price_at(i, j, minute)
        half = mid * float(self.md.spread_bps[i, j]) / 2e4
        return {"bid": round(mid - half, 4), "ask": round(mid + half, 4), "mid": round(mid, 4)}

    def _sigma(self, i: int, j: int) -> float:
        v = float(self.md.vol_intraday[i, j])
        return v if math.isfinite(v) and v > 0 else 0.015

    def _adv(self, i: int, j: int) -> float:
        a = float(self.md.adv20[i, j])
        return a if math.isfinite(a) and a > 0 else float(np.nan_to_num(self.md.volume[i, j], nan=1e6))

    # ------------------------------------------------------------------ broker quality
    def _q(self, o: TraderOrder) -> BrokerQuality:
        return BROKER_QUALITY.get(o.broker_id, NEUTRAL) if self.broker_quality else NEUTRAL

    def _impact_mult(self, o: TraderOrder, q: BrokerQuality, i: int, j: int) -> float:
        if q is NEUTRAL:
            return 1.0
        return q.impact_large if o.quantity >= LARGE_ORDER_PCT_ADV * self._adv(i, j) else q.impact_small

    def _venue_p(self, q: BrokerQuality, j: int) -> np.ndarray:
        p: np.ndarray = self.md.venue_share[j]
        if q.dark_mult == 1.0:
            return p
        p = p.copy()
        p[VENUES.index("DARK")] *= q.dark_mult
        out: np.ndarray = p / p.sum()
        return out

    def _broker_ref(self, q: BrokerQuality, mult: float) -> dict[str, object]:
        return {} if q is NEUTRAL else {"broker_impact_mult": mult, "broker_spread_mult": q.spread_mult}

    def _child(
        self,
        to: TraderOrder,
        venue: str,
        otype: str,
        qty: float,
        sent_minute: float,
        tif: str,
        limit: float | None,
    ) -> ChildOrder:
        sent = max(ts_at(self.md.sessions[self._i], sent_minute), to.start_ts)
        return ChildOrder(
            self.ids.new(sent),
            to.trader_order_id,
            self.run_id,
            to.broker_id,
            venue,
            otype,
            qty,
            limit,
            sent,
            tif,
            str(ChildStatus.NEW),
        )

    def _fill(
        self,
        to: TraderOrder,
        ch: ChildOrder,
        minute: float,
        price: float,
        qty: float,
        liq: str,
        state: str,
        model: str,
        ref: dict[str, object],
        commission_bps: float | None = None,
    ) -> Fill:
        ts = ts_at(self.md.sessions[self._i], minute)
        ts = max(ts, ch.sent_ts)
        ts = min(ts, to.end_ts)
        px = _round_px(price, liq)
        cb = to.commission_bps if commission_bps is None else commission_bps
        return Fill(
            self.ids.new(ts),
            ch.child_order_id,
            to.trader_order_id,
            to.pm_order_id,
            self.run_id,
            to.broker_id,
            ch.venue_mic,
            ts,
            px,
            qty,
            liq,
            state,
            _fee(ch.venue_mic, liq, qty) if model != "T0_CLOSE" else 0.0,
            round(cb * px * qty / 1e4, 4),
            model,
            ref,
            to.permno,
            to.side,
        )

    # ------------------------------------------------------------------ main
    def execute(self, i: int, orders: list[TraderOrder]) -> DayResult:
        self._i = i
        self._lc = self.learned.predict_day(i, orders) if self.learned else {}
        children: list[ChildOrder] = []
        fills: list[Fill] = []
        moc_q: dict[tuple[int, int], float] = defaultdict(float)
        for o in orders:
            if o.strategy in (Strategy.MOC, Strategy.LOC):
                moc_q[(self.md.j(o.permno), side_sign(o.side))] += o.quantity
        rng = component_rng(self.seed, "execution", self.md.sessions[i])
        # separate stream: fill draws never move the execution stream's draws
        frng = component_rng(self.seed, "fill", self.md.sessions[i]) if self.fill_model else rng
        for o in orders:
            j = self.md.j(o.permno)
            if not math.isfinite(float(self.md.prc[i, j])):
                o.status = str(TraderStatus.EXPIRED)
                continue
            if self.model == ExecutionModel.T0:
                c, f = self._t0(o, i, j)
            elif "answer_key" in o.params:
                c, f = self._generator(o, i, j, rng)
            elif o.strategy == Strategy.INTERNAL_CROSS:
                c, f = self._cross(o, i, j)
            elif o.strategy == Strategy.PORTFOLIO_TRADE:
                c, f = self._portfolio(o, i, j)
            elif o.strategy == Strategy.RISK_BID:
                c, f = self._risk_bid(o, i, j)
            elif o.strategy in (Strategy.MOC, Strategy.LOC):
                c, f = self._auction(o, i, j, moc_q[(j, side_sign(o.side))])
            elif self.model == ExecutionModel.T2:
                c, f = self._t2(o, i, j, rng, frng)
            elif self.fill_model is not None:
                c, f = self._t1_fill(o, i, j, rng, frng)
            else:
                c, f = self._t1_continuous(o, i, j, rng)
            filled = sum(x.quantity for x in f)
            o.filled_qty = filled
            o.status = str(
                TraderStatus.FILLED
                if filled >= o.quantity - 1e-9
                else TraderStatus.EXPIRED
                if filled == 0
                else TraderStatus.PARTIAL
            )
            if o.status == TraderStatus.PARTIAL:
                o.status = str(
                    TraderStatus.EXPIRED
                )  # window closed with quantity left: explicit, never silent
                o.params = {**o.params, "unfilled": o.quantity - filled}
            for ch in c:
                q = sum(x.quantity for x in f if x.child_order_id == ch.child_order_id)
                ch.status = str(
                    ChildStatus.FILLED
                    if q >= ch.quantity - 1e-9
                    else ChildStatus.CANCELLED
                    if q == 0
                    else ChildStatus.PARTIAL
                )
            children += c
            fills += f
        return DayResult(children, fills)

    # ------------------------------------------------------------------ T0
    def _t0(self, o: TraderOrder, i: int, j: int) -> tuple[list[ChildOrder], list[Fill]]:
        venue = self.md.primary[j]
        ch = self._child(
            o, venue, str(OrderType.MOC), o.quantity, minutes_from_open(time(15, 45)), str(Tif.AT_CLOSE), None
        )
        px = float(self.md.prc[i, j])
        f = self._fill(
            o,
            ch,
            390,
            px,
            o.quantity,
            str(Liquidity.AUCTION),
            str(MarketState.CLOSING_AUCTION),
            "T0_CLOSE",
            {"close": px, "mid": px},
            commission_bps=0.0,
        )
        f.fees_usd = 0.0
        return [ch], [f]

    def _cross(self, o: TraderOrder, i: int, j: int) -> tuple[list[ChildOrder], list[Fill]]:
        ch = self._child(
            o,
            "INTERNAL",
            str(OrderType.CROSS),
            o.quantity,
            minutes_from_open(time(15, 50)),
            str(Tif.AT_CLOSE),
            None,
        )
        px = float(self.md.prc[i, j])
        f = self._fill(
            o,
            ch,
            390,
            px,
            o.quantity,
            str(Liquidity.CROSS),
            str(MarketState.CLOSING_AUCTION),
            "NETTING_CROSS",
            {"close": px, "mid": px},
            commission_bps=0.0,
        )
        return [ch], [f]

    def _portfolio(self, o: TraderOrder, i: int, j: int) -> tuple[list[ChildOrder], list[Fill]]:
        venue = self.md.primary[j]
        ch = self._child(
            o, venue, str(OrderType.MOC), o.quantity, minutes_from_open(time(15, 45)), str(Tif.AT_CLOSE), None
        )
        px = float(self.md.prc[i, j])
        f = self._fill(
            o,
            ch,
            390,
            px,
            o.quantity,
            str(Liquidity.AUCTION),
            str(MarketState.CLOSING_AUCTION),
            f"{self.model}_PT_CLOSE_GUARANTEE",
            {"close": px, "mid": px},
        )
        f.fees_usd = 0.0
        return [ch], [f]

    def _risk_bid(self, o: TraderOrder, i: int, j: int) -> tuple[list[ChildOrder], list[Fill]]:
        """Principal fill at the close; the quoted premium is ``o.commission_bps``."""
        ch = self._child(
            o,
            "OTC",
            str(OrderType.CROSS),
            o.quantity,
            minutes_from_open(time(15, 45)),
            str(Tif.AT_CLOSE),
            None,
        )
        px = float(self.md.prc[i, j])
        f = self._fill(
            o,
            ch,
            390,
            px,
            o.quantity,
            str(Liquidity.CROSS),
            str(MarketState.CLOSING_AUCTION),
            f"{self.model}_RISK_BID",
            {"close": px, "mid": px, "risk_bid": o.params.get("risk_bid")},
        )
        f.fees_usd = 0.0
        return [ch], [f]

    def _auction(self, o: TraderOrder, i: int, j: int, q_agg: float) -> tuple[list[ChildOrder], list[Fill]]:
        md = self.md
        venue = md.primary[j]
        ch = self._child(
            o,
            venue,
            str(OrderType.MOC if o.strategy == Strategy.MOC else OrderType.LOC),
            o.quantity,
            minutes_from_open(time(15, 45)),
            str(Tif.AT_CLOSE),
            o.params.get("limit"),
        )
        flags = []
        p_auc = float(md.auc_price[i, j])
        if md.auc_price_fb[i, j] or not math.isfinite(p_auc):
            p_auc = float(md.prc[i, j])
            flags.append("AUCTION_FALLBACK_CRSP")
        v_auc = float(md.auc_vol[i, j])
        if md.auc_vol_fb[i, j]:
            flags.append("AUCVOL_FALLBACK_MEDIAN")
        s = side_sign(o.side)
        same = (md.imbalance[i, j] > 0 and s > 0) or (md.imbalance[i, j] < 0 and s < 0)
        dp = auction_impact_bps(q_agg, v_auc, self._sigma(i, j), bool(same), self.cost)
        bq = self._q(o)
        if bq.auction_mult != 1.0:
            dp *= bq.auction_mult
        px = p_auc * (1 + s * dp / 1e4)
        limit = o.params.get("limit")
        if o.strategy == Strategy.LOC and limit is not None and s * (px - float(limit)) > 1e-9:
            return [ch], []  # the auction cleared outside the limit: the LOC does not execute
        ref: dict[str, object] = {
            "auction_price": p_auc,
            "auction_volume": v_auc,
            "imbalance": float(md.imbalance[i, j]),
            "reference_price": round(float(md.prc[i, j] / (1 + md.dislocation_bps[i, j] / 1e4)), 4),
            "impact_bps": round(dp, 4),
            "q_over_auction": q_agg / v_auc if v_auc > 0 else None,
            "mid": p_auc,
            "flags": flags,
        }
        f = self._fill(
            o,
            ch,
            390,
            px,
            o.quantity,
            str(Liquidity.AUCTION),
            str(MarketState.CLOSING_AUCTION),
            f"{self.model}_AUCTION",
            ref,
        )
        return [ch], [f]

    # ------------------------------------------------------------------ continuous (T1)
    def _pov_rate(self, o: TraderOrder) -> float:
        return float(o.params.get("pov_rate", DEFAULT_POV))

    def _continuous_volume(self, i: int, j: int) -> float:
        md = self.md
        cont = float(np.nan_to_num(md.volume[i, j])) - float(np.nan_to_num(md.auc_vol[i, j]))
        return cont if cont > 0 else self._adv(i, j)

    def _pov_plan(self, o: TraderOrder, i: int, j: int, a: float, b: float) -> tuple[float, float]:
        """(end minute, executable quantity) for a POV that trades ``pov_rate`` of the day's
        continuous volume from minute ``a``: it ends early once done, or runs to ``b`` short."""
        rate = self._pov_rate(o)
        curve = self.intra.minute_curve()
        lo, hi = int(max(a, 0.0)), max(int(max(a, 0.0)) + 1, int(math.ceil(min(b, 390.0))))
        cap = rate * self._continuous_volume(i, j) * np.cumsum(curve[lo:hi])
        if cap[-1] >= o.quantity:
            k = int(np.searchsorted(cap, o.quantity))
            prev = float(cap[k - 1]) if k > 0 else 0.0
            frac = (o.quantity - prev) / (float(cap[k]) - prev) if cap[k] > prev else 1.0
            return min(lo + k + frac, b), o.quantity
        return b, float(math.floor(cap[-1]))

    def _twap_factors(self, minutes: np.ndarray, a: float, b: float) -> np.ndarray:
        """sqrt(participation of each evenly timed slice / the order's average participation):
        a TWAP slice in a thin minute takes a larger share of its volume and pays more impact."""
        curve = self.intra.minute_curve()
        n = len(minutes)
        a, b = max(a, 0.0), min(b, 390.0)
        if n == 0 or b <= a:
            return np.ones(n)
        edges = np.linspace(a, b, n + 1)
        cum = np.concatenate([[0.0], np.cumsum(curve)])
        vol = np.interp(edges, np.arange(len(cum)), cum)
        v_k = np.diff(vol) / np.diff(edges)
        v_bar = (vol[-1] - vol[0]) / (b - a)
        out: np.ndarray = np.clip(np.sqrt(v_bar / np.maximum(v_k, 1e-12)), 0.5, 3.0)
        return out

    def _slices(
        self, o: TraderOrder, i: int, j: int, rng: np.random.Generator
    ) -> tuple[np.ndarray, np.ndarray, list[str], np.ndarray]:
        """Slice times, quantities, venues and per-slice impact factors (1 except for TWAP)."""
        t0, t1 = (
            o.start_ts.astimezone(self.intra.local(o.start_ts).tzinfo).time(),
            self.intra.local(o.end_ts).time(),
        )
        a, b = minutes_from_open(t0), minutes_from_open(t1)
        total = o.quantity
        if o.strategy == Strategy.ALGO_POV:
            b, total = self._pov_plan(o, i, j, a, b)
        notional = total * float(self.md.prc[i, j])
        n = int(np.clip(round(3 + 4 * math.log10(1 + notional / 50_000)), 3, 30))
        n = int(min(n, max(1, total)))
        front = 2.5 if o.strategy == Strategy.ALGO_IS else 0.0
        twap = o.strategy == Strategy.ALGO_TWAP
        if o.strategy == Strategy.ALGO_POV:
            minutes = self.intra.schedule_minutes(a, b, n, front)
        else:
            minutes = self.intra.schedule(t0, t1, n, front, flat=twap)
        base = np.floor(total / n)
        qty = np.full(n, base)
        qty[: int(total - base * n)] += 1
        keep = qty > 0
        venues = list(rng.choice(VENUES, n, p=self._venue_p(self._q(o), j)))
        fac = self._twap_factors(minutes, a, b) if twap else np.ones(n)
        return minutes[keep], qty[keep], [v for v, k in zip(venues, keep, strict=True) if k], fac[keep]

    def _algo_ref(self, o: TraderOrder, f: float) -> dict[str, object]:
        if o.strategy == Strategy.ALGO_TWAP:
            return {"twap_factor": round(float(f), 4)}
        if o.strategy == Strategy.ALGO_POV:
            return {"pov_rate": self._pov_rate(o)}
        return {}

    def _learned_imp(
        self, o: TraderOrder, imp: float, mult: float, adv: float, sig: float, spread_part: float | None
    ) -> tuple[float, dict[str, object]]:
        """T1's charged cost for a continuous order under ``cost.model = learned``: the model's prediction (times
        the broker's impact multiplier; less ``spread_part`` when the spread is charged per fill), plus T1's
        participation impact when ``learned_add_t1_impact``. Orders it cannot price keep the formula, flagged."""
        if self.learned is None:
            return imp, {}
        b = self._lc.get(o.trader_order_id)
        if b is None:
            return imp, {"cost_model": "formula", "flags": [FALLBACK_FLAG]}
        if spread_part is not None:
            b = max(b - spread_part, 0.0)
        new = mult * b
        if self.cost.learned_add_t1_impact:
            new += mult * participation_impact_bps(o.quantity, adv, sig, self.cost)
        return new, {
            "cost_model": self.learned.name,
            "cost_model_sha": self.learned.sha[:12],
            "learned_bps": round(b, 4),
        }

    def _t2_learned(
        self, o: TraderOrder, bq: BrokerQuality, i: int, j: int
    ) -> tuple[float, float, dict[str, object], list[str]]:
        """T2 hybrid (``cost.model = learned``): T2 prices slices at the real minute mid and charges crossing slices
        the half-spread, with no cost for size beyond the touch. The learned model's cost less that half-spread is
        the expected cost of walking deeper into the book: charged on crossing slices. Returns (depth bps, T1 impact
        bps when ``learned_add_t1_impact``, tags and flags for the fills); a trader order the model cannot price stays plain
        T2, flagged."""
        if self.learned is None or str(o.strategy) not in LEARNED_STRATEGIES:
            return 0.0, 0.0, {}, []
        b = self._lc.get(o.trader_order_id)
        if b is None:
            return 0.0, 0.0, {"cost_model": "replay"}, [FALLBACK_FLAG]
        mult = self._impact_mult(o, bq, i, j) if bq is not NEUTRAL else 1.0
        half = 0.5 * float(np.nan_to_num(self.md.spread_bps[i, j]))
        depth = mult * max(b - half, 0.0)
        t1 = 0.0
        if self.cost.learned_add_t1_impact:
            t1 = mult * participation_impact_bps(o.quantity, self._adv(i, j), self._sigma(i, j), self.cost)
        ref = {
            "cost_model": self.learned.name,
            "cost_model_sha": self.learned.sha[:12],
            "learned_bps": round(b, 4),
            "learned_depth_bps": round(depth, 4),
        }
        return depth, t1, ref, []

    def _t1_continuous(
        self, o: TraderOrder, i: int, j: int, rng: np.random.Generator
    ) -> tuple[list[ChildOrder], list[Fill]]:
        md = self.md
        s = side_sign(o.side)
        sig, adv, spr = self._sigma(i, j), self._adv(i, j), float(md.spread_bps[i, j])
        bq = self._q(o)
        mult = self._impact_mult(o, bq, i, j)
        if bq is not NEUTRAL:  # broker profiles scale the impact and the half spread separately
            imp = mult * participation_impact_bps(o.quantity, adv, sig, self.cost)
            if o.strategy in (Strategy.ALGO_IS, Strategy.HIGH_TOUCH):
                imp += 0.5 * spr * bq.spread_mult
        elif o.strategy in (Strategy.ALGO_IS, Strategy.HIGH_TOUCH):
            imp = arrival_is_bps(o.quantity, adv, sig, spr, self.cost)
        else:
            imp = participation_impact_bps(o.quantity, adv, sig, self.cost)
        imp, cost_ref = self._learned_imp(
            o, imp, mult if bq is not NEUTRAL else 1.0, adv, sig, spread_part=None
        )
        passive_share = 0.45 if bq.passive_share is None else bq.passive_share
        minutes, qty, venues, facs = self._slices(o, i, j, rng)
        children, fills = [], []
        base_imp = imp
        for m, q, v, fac in zip(minutes, qty, venues, facs, strict=True):
            imp = base_imp * float(fac)
            liq = (
                Liquidity.MIDPOINT
                if v == "DARK"
                else (Liquidity.ADD if rng.random() < passive_share else Liquidity.REMOVE)
            )
            otype = OrderType.MIDPOINT_PEG if v == "DARK" else OrderType.LIMIT
            ref = self._ref(i, j, float(m))
            px = ref["mid"] * (1 + s * imp / 1e4)
            ch = self._child(
                o, v, str(otype), float(q), float(m) - 0.05, str(Tif.DAY), round(px * (1 + s * 0.002), 2)
            )
            children.append(ch)
            fills.append(
                self._fill(
                    o,
                    ch,
                    float(m),
                    px,
                    float(q),
                    str(liq),
                    str(MarketState.CONTINUOUS_TRADING),
                    f"T1_{o.strategy}",
                    {
                        **ref,
                        "impact_bps": round(imp, 4),
                        **self._algo_ref(o, fac),
                        **self._broker_ref(bq, mult),
                        **cost_ref,
                    },
                )
            )
        return children, fills

    # ------------------------------------------------------------------ continuous with a fill model (T1)
    def _t1_fill(
        self, o: TraderOrder, i: int, j: int, rng: np.random.Generator, frng: np.random.Generator
    ) -> tuple[list[ChildOrder], list[Fill]]:
        """T1 slices with uncertain passive fills. The schedule, venues and the passive/aggressive
        choice use the same draws as ``_t1_continuous`` (so a fill-model study changes only the fill
        outcomes); the impact is the participation term and the spread is charged per fill."""
        md, fm, fp = self.md, self.fill_model, self.fillp
        assert fm is not None  # noqa: S101 - type narrowing only
        s = side_sign(o.side)
        bq = self._q(o)
        mult = self._impact_mult(o, bq, i, j)
        base_imp = participation_impact_bps(o.quantity, self._adv(i, j), self._sigma(i, j), self.cost)
        if bq is not NEUTRAL:
            base_imp *= mult
        # the spread is charged per crossing fill below: a learned total cost contributes beyond half of it
        base_imp, cost_ref = self._learned_imp(
            o,
            base_imp,
            mult if bq is not NEUTRAL else 1.0,
            self._adv(i, j),
            self._sigma(i, j),
            spread_part=0.5 * float(md.spread_bps[i, j]),
        )
        passive_share = fp.passive_share if bq.passive_share is None else bq.passive_share
        imp = base_imp
        minutes, qty, venues, facs = self._slices(o, i, j, rng)
        end_m = min(minutes_from_open(self.intra.local(o.end_ts).time()), 389.99)
        model = f"T1_{o.strategy}"
        children: list[ChildOrder] = []
        fills: list[Fill] = []
        algo: dict[str, object] = {}

        def quote(minute: float) -> tuple[dict[str, float], float, float]:
            ref = self._ref(i, j, minute)
            return ref, ref["mid"] * (1 + s * imp / 1e4), ref["ask"] - ref["mid"]

        def cross(venue: str, q: float, minute: float, extra: dict[str, object]) -> ChildOrder:
            extra = {**algo, **extra}
            ref, mid, half = quote(minute)
            px = mid + s * half * bq.spread_mult
            ch = self._child(
                o, venue, str(OrderType.LIMIT), q, minute - 0.01, str(Tif.IOC), round(px * (1 + s * 0.002), 2)
            )
            children.append(ch)
            fills.append(
                self._fill(
                    o,
                    ch,
                    minute,
                    px,
                    q,
                    str(Liquidity.REMOVE),
                    str(MarketState.CONTINUOUS_TRADING),
                    model,
                    {**ref, "impact_bps": round(imp, 4), "fill_model": self.fill_label, **extra, **cost_ref},
                )
            )
            return ch

        for m_, q_, v, fac in zip(minutes, qty, venues, facs, strict=True):
            m, q = float(m_), float(q_)
            imp = base_imp * float(fac)
            algo = {**self._algo_ref(o, fac), **self._broker_ref(bq, mult)}
            dark = v == "DARK"
            passive = dark or rng.random() < passive_share  # same draw as the ADD flip of _t1_continuous
            tau = min(fp.horizon_s, (end_m - m) * 60.0)
            if not passive or tau <= 0:
                cross(md.primary[j] if dark else v, q, m, {})
                continue
            ref, mid, half = quote(m)
            level = 1 if dark else fp.level
            limit = mid if dark else round(mid - s * (half + (level - 1) * TICK), 2)
            post = Posting(i, j, s, q, m * 60.0, tau, level, dark)
            est = fm.estimate(post)
            got = fm.sample(post, est, frng)
            ch = self._child(
                o,
                v,
                str(OrderType.MIDPOINT_PEG if dark else OrderType.LIMIT),
                q,
                m - 0.05,
                str(Tif.DAY),
                None if dark else limit,
            )
            ch.fill_estimate = {
                "model": self.fill_label,
                "level": level,
                "horizon_s": round(tau, 3),
                "dark": dark,
                "postings": [[round(m, 3), q, round(est.p_full, 6), round(est.e_frac, 6), got.filled]],
                **est.as_json(),
            }
            children.append(ch)
            if got.filled > 0:
                tf = m + got.seconds / 60.0
                px = quote(tf)[1] if dark else limit
                fills.append(
                    self._fill(
                        o,
                        ch,
                        tf,
                        px,
                        got.filled,
                        str(Liquidity.MIDPOINT if dark else Liquidity.ADD),
                        str(MarketState.CONTINUOUS_TRADING),
                        model,
                        {
                            **self._ref(i, j, tf),
                            "impact_bps": round(imp, 4),
                            "fill_model": self.fill_label,
                            "p_fill": round(est.p_full, 6),
                            "fill_how": got.how,
                            "rest_s": round(got.seconds, 3),
                            "limit": limit,
                            **algo,
                            **cost_ref,
                        },
                    )
                )
            rest = q - got.filled
            if rest > 0 and fp.unfilled == "cross":
                tc = min(m + tau / 60.0, end_m)
                c2 = cross(
                    md.primary[j] if dark else v,
                    rest,
                    tc,
                    {"cleanup_of": ch.child_order_id, "missed_limit": limit},
                )
                c2.fill_estimate = {
                    "model": self.fill_label,
                    "cleanup_of": ch.child_order_id,
                    "missed_limit": limit,
                }
        return children, fills

    # ------------------------------------------------------------------ T2
    def _t2(
        self,
        o: TraderOrder,
        i: int,
        j: int,
        rng: np.random.Generator,
        frng: np.random.Generator | None = None,
    ) -> tuple[list[ChildOrder], list[Fill]]:
        md = self.md
        s = side_sign(o.side)
        bq = self._q(o)
        curve = self.intra.minute_curve()
        cont = max(float(np.nan_to_num(md.volume[i, j])) - float(md.auc_vol[i, j]), 0.0)
        a = int(max(0, minutes_from_open(self.intra.local(o.start_ts).time())))
        b = int(min(390, math.ceil(minutes_from_open(self.intra.local(o.end_ts).time()))))
        # interval volume: real Trades Plus minute volume when the snapshot has it, else the
        # volume curve x the day's continuous volume (flagged on live data)
        real = self.intra.minute_volume(i, j)
        flags = [] if real is not None or self.intra.synthetic else ["INTRADAY_FALLBACK_DAILY"]
        ivol = real if real is not None and real[a:b].sum() > 0 else cont * curve
        w = ivol[a:b] / ivol[a:b].sum() if ivol[a:b].sum() > 0 else curve[a:b] / curve[a:b].sum()
        pov = o.strategy == Strategy.ALGO_POV
        rate = self._pov_rate(o) if pov else 0.0
        if o.strategy == Strategy.ALGO_TWAP:
            w = np.full(b - a, 1.0 / max(b - a, 1))  # even in time; thin minutes fall behind and catch up
        if pov:  # rate x each minute's volume until done; the rate replaces the interval cap
            target = np.minimum(np.cumsum(rate * ivol[a:b]), o.quantity)
        else:
            target = np.cumsum(o.quantity * w)
        done = 0.0
        fm, fp = self.fill_model, self.fillp
        missed = 0.0  # fill models: quantity a passive posting missed, crossed next minute
        depth_bps, t1_bps, cost_ref, cost_flags = self._t2_learned(o, bq, i, j)
        children: list[ChildOrder] = []
        fills: list[Fill] = []
        bucket: ChildOrder | None = None
        for k, m in enumerate(range(a, b)):
            cap = math.floor((rate if pov else self.cost.t2_interval_cap) * ivol[m])
            want = math.floor(target[k] - done)
            q = float(min(max(want, 0), cap, o.quantity - done))
            if (m - a) % 5 == 0 or bucket is None:
                v = str(rng.choice(VENUES, p=self._venue_p(bq, j)))
                bucket = self._child(
                    o,
                    v,
                    str(OrderType.MIDPOINT_PEG if v == "DARK" else OrderType.LIMIT),
                    float(min(o.quantity - done, max(cap, 1) * 5)),
                    m,
                    str(Tif.DAY),
                    None,
                )
                children.append(bucket)
            if q <= 0:
                continue
            behind = (target[k] - done - q) > 0 or want > cap
            if fm is not None:
                # with a fill model, "behind" means at least one whole share behind schedule (the
                # original test is true for any fractional remainder, so nearly every lit slice
                # crossed); a missed posting is caught up aggressively
                behind = (target[k] - done - q) >= 1 or want > cap or (missed > 0 and fp.unfilled == "cross")
            ref = self._ref(i, j, m + 0.5)
            half = (ref["ask"] - ref["mid"]) * bq.spread_mult
            liq = (
                Liquidity.MIDPOINT
                if bucket.venue_mic == "DARK"
                else Liquidity.REMOVE
                if behind
                else Liquidity.ADD
            )
            px = ref["mid"] + (s * half if liq == Liquidity.REMOVE else 0.0)
            minute = m + 0.5
            extra: dict[str, object] = {}
            if fm is not None and liq != Liquidity.REMOVE:
                dark = liq == Liquidity.MIDPOINT
                level = 1 if dark else fp.level
                post = Posting(i, j, s, q, m * 60.0, min(fp.horizon_s, 60.0), level, dark)
                est = fm.estimate(post)
                got = fm.sample(post, est, frng if frng is not None else rng)
                fe = bucket.fill_estimate or {
                    "model": self.fill_label,
                    "level": level,
                    "horizon_s": post.horizon_s,
                    "dark": dark,
                    "postings": [],
                    "source": est.source,
                }
                fe["postings"].append([float(m), q, round(est.p_full, 6), round(est.e_frac, 6), got.filled])
                if est.flags:
                    fe["flags"] = sorted(set(fe.get("flags", [])) | set(est.flags))
                bucket.fill_estimate = fe
                missed = q - got.filled
                if got.filled <= 0:
                    continue
                q, minute = got.filled, m + got.seconds / 60.0
                ref_q = self._ref(i, j, m)  # quotes when the order was posted
                px = (
                    ref_q["mid"]
                    if dark
                    else round(ref_q["mid"] - s * (ref_q["ask"] - ref_q["mid"] + (level - 1) * TICK), 2)
                )
                extra = {"fill_model": self.fill_label, "p_fill": round(est.p_full, 6), "fill_how": got.how}
            elif fm is not None:
                missed = max(missed - q, 0.0)
                extra = {"fill_model": self.fill_label}
            if depth_bps or t1_bps:  # the learned depth beyond the touch: crossing slices only
                charged = (depth_bps if liq == Liquidity.REMOVE else 0.0) + t1_bps
                px = px + s * ref["mid"] * charged / 1e4
                extra = {**extra, "learned_charged_bps": round(charged, 4)}
            fills.append(
                self._fill(
                    o,
                    bucket,
                    minute,
                    px,
                    q,
                    str(liq),
                    str(MarketState.CONTINUOUS_TRADING),
                    "T2_REPLAY",
                    {
                        **ref,
                        "interval_volume": float(ivol[m]),
                        "cap": cap,
                        "flags": flags + cost_flags,
                        **({"pov_rate": rate} if pov else {}),
                        **extra,
                        **cost_ref,
                    },
                )
            )
            done += q
        # child quantities = what each child was actually worked for
        by_child: dict[str, float] = defaultdict(float)
        for f in fills:
            by_child[f.child_order_id] += f.quantity
        for ch in children:
            ch.quantity = (
                max(by_child.get(ch.child_order_id, 0.0), 1.0)
                if by_child.get(ch.child_order_id)
                else ch.quantity
            )
        return children, fills

    # ------------------------------------------------------------------ Phase 1 generator
    def _generator(
        self, o: TraderOrder, i: int, j: int, rng: np.random.Generator
    ) -> tuple[list[ChildOrder], list[Fill]]:
        """Price = VWAP x (1 + s c + xi): c injected cost, xi order-level noise (both in the answer key)."""
        key = o.params["answer_key"]
        s = side_sign(o.side)
        vwap = float(self.md.vwap[i, j])
        minutes, qty, venues, _ = self._slices(o, i, j, rng)
        jit = rng.normal(0, 3.0, len(qty))
        jit -= (jit * qty).sum() / qty.sum()  # slice jitter nets to zero at order level
        children, fills = [], []
        for m, q, v, e in zip(minutes, qty, venues, jit, strict=True):
            liq = (
                Liquidity.MIDPOINT
                if v == "DARK"
                else (Liquidity.ADD if rng.random() < 0.45 else Liquidity.REMOVE)
            )
            px = vwap * (1 + s * (key["injected_cost_bps"] + key["noise_bps"] + e) / 1e4)
            ch = self._child(
                o,
                v,
                str(OrderType.MIDPOINT_PEG if v == "DARK" else OrderType.LIMIT),
                float(q),
                float(m) - 0.05,
                str(Tif.DAY),
                None,
            )
            children.append(ch)
            ref = self._ref(i, j, float(m))
            fills.append(
                self._fill(
                    o,
                    ch,
                    float(m),
                    round(px, 4),
                    float(q),
                    str(liq),
                    str(MarketState.CONTINUOUS_TRADING),
                    "GEN_VWAP",
                    {**ref, "vwap_day": vwap},
                )
            )
            fills[-1].price = round(px, 4)
        return children, fills


def end_of_window(o: TraderOrder) -> timedelta:
    return o.end_ts - o.start_ts
