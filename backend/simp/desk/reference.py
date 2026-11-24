"""Simulated counterparties: brokers, desks and venues (seeded into the DB; editable in Settings)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Broker:
    broker_id: str
    name: str
    commission_bps: float
    specialty: str
    portfolio_fee_bps: float | None = None


@dataclass(frozen=True)
class Venue:
    mic: str
    name: str
    kind: str  # LIT | DARK | INTERNAL
    supports_auction: bool
    fee_remove: float  # USD / share (positive = cost)
    fee_add: float  # negative = rebate
    fee_auction: float
    fee_midpoint: float


BROKERS: dict[str, Broker] = {
    b.broker_id: b
    for b in [
        Broker("BRK_A", "Broker A (algorithmic)", 1.5, "ALGO"),
        Broker("BRK_B", "Broker B (close specialist)", 1.0, "AUCTION"),
        Broker("BRK_C", "Broker C (portfolio trading)", 0.0, "PORTFOLIO", portfolio_fee_bps=2.0),
        Broker("BRK_D", "Broker D (high touch)", 3.0, "HIGH_TOUCH"),
        Broker("BRK_E", "Broker E (algorithmic, low cost)", 1.0, "ALGO"),
        Broker("INTERNAL", "Internal cross", 0.0, "CROSS"),
    ]
}


@dataclass(frozen=True)
class BrokerQuality:
    """How well a broker executes (``RunConfig.broker_quality = "profiles"``). Each factor scales
    the simulator's base model; 1.0 everywhere is the uniform broker every run used before."""

    impact_small: float = 1.0  # x modelled impact, orders under LARGE_ORDER_PCT_ADV of ADV
    impact_large: float = 1.0  # x modelled impact, orders at or above it
    spread_mult: float = 1.0  # x the half spread paid when a slice crosses
    auction_mult: float = 1.0  # x closing-auction impact (MOC / LOC)
    passive_share: float | None = None  # share of lit slices posted passively; None = the run's
    dark_mult: float = 1.0  # x the name's dark-pool share when routing slices


NEUTRAL = BrokerQuality()
LARGE_ORDER_PCT_ADV = 0.01
# Placeholder profiles that give the desk real trade-offs (cost versus quality, small versus large
# orders, intraday versus the close). They are illustrative, not calibrated: replace them with
# figures from real broker TCA before presenting broker comparisons.
BROKER_QUALITY: dict[str, BrokerQuality] = {
    "BRK_A": BrokerQuality(0.85, 0.95, 0.90, 1.00, 0.55, 1.2),  # strong algos: best on small orders
    "BRK_B": BrokerQuality(
        1.20, 1.25, 1.00, 0.85, 0.40, 0.8
    ),  # close specialist: good auction, weak intraday
    "BRK_C": BrokerQuality(1.10, 1.15, 1.00, 1.00, 0.45, 1.0),  # portfolio-trading desk
    "BRK_D": BrokerQuality(1.15, 0.70, 0.80, 1.00, 0.50, 1.8),  # high touch: dear on small, finds blocks
    "BRK_E": BrokerQuality(
        1.10, 1.30, 1.10, 1.00, 0.35, 0.8
    ),  # low-cost algos: cheap commission, more impact
}


VENUES: dict[str, Venue] = {
    v.mic: v
    for v in [
        Venue("XNYS", "NYSE", "LIT", True, 0.0030, -0.0020, 0.0010, 0.0010),
        Venue("XNAS", "Nasdaq", "LIT", True, 0.0030, -0.0021, 0.0010, 0.0010),
        Venue("ARCX", "NYSE Arca", "LIT", True, 0.0030, -0.0020, 0.0010, 0.0010),
        Venue("BATS", "Cboe BZX", "LIT", True, 0.0030, -0.0020, 0.0010, 0.0010),
        Venue("EDGX", "Cboe EDGX", "LIT", False, 0.0029, -0.0020, 0.0, 0.0010),
        Venue("IEXG", "IEX", "LIT", False, 0.0009, 0.0, 0.0, 0.0009),
        Venue("MEMX", "MEMX", "LIT", False, 0.0029, -0.0022, 0.0, 0.0010),
        Venue("DARK", "Broker dark pools (ATS)", "DARK", False, 0.0010, 0.0010, 0.0, 0.0010),
        Venue("INTERNAL", "Internal cross", "INTERNAL", False, 0.0, 0.0, 0.0, 0.0),
        Venue("OTC", "Broker principal (off-exchange, at the close)", "INTERNAL", False, 0.0, 0.0, 0.0, 0.0),
    ]
}

DESKS = {"DESK_US_EQ": "US equity index desk"}
