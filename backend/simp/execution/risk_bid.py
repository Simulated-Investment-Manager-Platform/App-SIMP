r"""Broker risk bid (principal program trade) pricing.

A broker takes the whole program onto its own book at the official close and charges one premium
in bps on the program's notional. SIMP prices it pre-trade, from data up to the prior close, the
way a broker quotes a bid before the close:

    unwind days      T_k   = q_k / (unwind_pov * ADV_k)                  (capped at 20 sessions)
    unwind impact    I_k   = impact_mult * Y sigma_k sqrt(q_k / ADV_k)   (the participation law, bps)
    holding risk     r_k   = N_k sigma_k sqrt(T_k / 3)                   (USD; linear unwind, Almgren-Chriss)
    program risk     sd    = sqrt((1 - rho) sum r_k^2 + rho (sum s_k r_k)^2)
    premium (bps)    base_bps + sum_k N_k I_k / sum N_k + risk_aversion * sd / sum N_k

``s_k`` is +1 for a buy and -1 for a sell, so a balanced program (sell the deletion, buy the
addition) hedges its own market risk and is quoted tighter than a one-sided one. ``rho`` is the
average pairwise correlation; ``rho = 0`` models a broker that hedges the market with futures.
The premium is charged as commission at the closing price and is capped at ``max_bps``.

The default parameters are placeholders chosen to give quotes of the right order for liquid
large caps (a few bps to a few tens of bps); calibrate them to real bids before quoting results.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from simp.config.run_config import CostModelParams
from simp.execution.impact import participation_impact_bps

MAX_UNWIND_DAYS = 20.0


class RiskBidParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_bps: float = Field(2.0, ge=0.0, le=50.0)
    impact_mult: float = Field(0.8, ge=0.0, le=3.0)
    unwind_pov: float = Field(0.10, gt=0.0, le=0.5)
    risk_aversion: float = Field(0.5, ge=0.0, le=5.0)
    rho: float = Field(0.3, ge=0.0, le=1.0)
    max_bps: float = Field(100.0, gt=0.0, le=1000.0)


RISK_BID_KEYS = frozenset(RiskBidParams.model_fields)


@dataclass
class BidName:
    key: str  # trader order id
    side: int  # +1 buy, -1 sell
    qty: float
    price: float  # prior close
    adv: float
    sigma_d: float


@dataclass
class BidQuote:
    premium_bps: float
    base_bps: float
    impact_bps: float
    risk_bps: float
    notional: float
    n_names: int
    gross_risk_usd: float
    program_risk_usd: float
    per_name: dict[str, dict[str, float]]

    def as_json(self) -> dict[str, Any]:
        return {
            "premium_bps": round(self.premium_bps, 4),
            "base_bps": round(self.base_bps, 4),
            "impact_bps": round(self.impact_bps, 4),
            "risk_bps": round(self.risk_bps, 4),
            "notional": round(self.notional, 2),
            "n_names": self.n_names,
            "diversification": round(self.program_risk_usd / self.gross_risk_usd, 4)
            if self.gross_risk_usd > 0
            else None,
        }


def quote_program(names: list[BidName], p: RiskBidParams, cost: CostModelParams) -> BidQuote:
    notional = 0.0
    impact_usd = 0.0
    r2 = 0.0
    signed = 0.0
    gross = 0.0
    per: dict[str, dict[str, float]] = {}
    for n in names:
        if n.qty <= 0 or not math.isfinite(n.price) or n.price <= 0:
            continue
        adv = n.adv if math.isfinite(n.adv) and n.adv > 0 else 0.0
        sig = n.sigma_d if math.isfinite(n.sigma_d) and n.sigma_d > 0 else 0.015
        N = n.qty * n.price
        days = min(n.qty / (p.unwind_pov * adv), MAX_UNWIND_DAYS) if adv else MAX_UNWIND_DAYS
        imp = p.impact_mult * participation_impact_bps(n.qty, adv, sig, cost) if adv else p.max_bps
        r = N * sig * math.sqrt(days / 3.0)
        notional += N
        impact_usd += N * imp / 1e4
        r2 += r * r
        signed += n.side * r
        gross += r
        per[n.key] = {"unwind_days": days, "name_impact_bps": imp, "risk_usd": r}
        if adv:
            per[n.key]["pct_adv"] = n.qty / adv
    if notional <= 0:
        return BidQuote(p.base_bps, p.base_bps, 0.0, 0.0, 0.0, 0, 0.0, 0.0, per)
    sd = math.sqrt(max((1 - p.rho) * r2 + p.rho * signed * signed, 0.0))
    impact_bps = impact_usd / notional * 1e4
    risk_bps = p.risk_aversion * sd / notional * 1e4
    premium = min(p.base_bps + impact_bps + risk_bps, p.max_bps)
    return BidQuote(premium, p.base_bps, impact_bps, risk_bps, notional, len(per), gross, sd, per)
