"""Run-config schema. A run is fully described by this config, the data manifest hashes and
the git SHA. Validation is explicit (Pydantic validators), never bare ``assert``."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from simp.domain.enums import ExecutionModel, Instruction, TimingRule, Urgency
from simp.errors import DataWindowError


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bootstrap: date = date(2022, 6, 21)
    start: date = date(2022, 7, 1)
    end: date = date(2026, 6, 30)

    @model_validator(mode="after")
    def check(self) -> Window:
        if self.start > self.end:
            raise ValueError(f"start {self.start} is after end {self.end}")
        if self.bootstrap > self.start:
            raise ValueError(f"bootstrap {self.bootstrap} is after start {self.start}")
        return self


def check_release(window: Window, first: date, last: date) -> None:
    """The handoff's ``assert start >= first and end <= last or mode == 'cache'`` parsed as
    ``(a and b) or c``. Here every bound is always checked."""
    if window.bootstrap < first or window.end > last:
        raise DataWindowError(
            f"data release covers {first}..{last}, run asks {window.bootstrap}..{window.end}"
        )


class FlowConfig(BaseModel):
    """F_t = AUM_{t-1} (mu + sigma eps_t + J_t), eps AR(1) with Student-t innovations."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    preset: Literal["default", "notebook_seeded", "none", "custom", "file"] = "default"
    mu_bps: float = 0.0
    sigma_bps: float = 10.0
    phi: float = Field(0.3, ge=-0.99, le=0.99)
    nu: float = Field(4.0, gt=2.0)
    jump_prob: float = Field(0.005, ge=0.0, le=1.0)
    jump_min_bps: float = -200.0
    jump_max_bps: float = -50.0
    flow_file: str | None = None  # CSV "date,amount" replaces the generator
    min_ticket_usd: float = 5_000.0
    min_ticket_nav_bps: float = 0.1
    cash_buffer_bps: float = 10.0
    cash_sweep: bool = True  # reinvest dividends / residual cash above the buffer daily
    netting: bool = True

    @model_validator(mode="after")
    def check(self) -> FlowConfig:
        if self.jump_min_bps > self.jump_max_bps:
            raise ValueError("jump_min_bps must be <= jump_max_bps")
        if self.preset == "file" and not self.flow_file:
            raise ValueError("preset 'file' needs flow_file")
        return self

    @classmethod
    def from_preset(cls, name: str) -> FlowConfig:
        if name == "none":
            return cls(enabled=False, preset="none", cash_sweep=False, cash_buffer_bps=0.0)
        if name == "notebook_seeded":
            return cls(preset="notebook_seeded", sigma_bps=0.5, jump_prob=0.0, phi=0.0)
        return cls()


class CostModelParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    Y: float = 0.7
    beta: float = 0.5
    kappa: float = 0.5
    lam: float = 0.5
    auction_cap: float = 0.25  # excess over 25% of expected auction volume spills to continuous
    t2_interval_cap: float = 0.10  # T2: max share of each interval's volume
    moc_auction_share: float | None = Field(None, gt=0, le=0.5)  # overrides the desk policy's 5% MOC share
    # What continuous orders (TWAP/VWAP/POV/IS/high touch) are charged: SIMP's formula above, or a learned
    # pre-trade cost model registered in the lake (simp/analytics/tca_models.py; docs/tca-regression.md). T1
    # charges its prediction as the order's cost; T2 (a hybrid) charges crossing slices its cost beyond the
    # half-spread, on top of the real minute prices.
    model: Literal["formula", "learned"] = "formula"
    learned: str = "ensemble_daily"  # registered model name; pinned to learned_sha when the run is submitted
    learned_sha: str | None = None
    # The models learned from replays with no market-impact feedback, so they understate large orders' lasting
    # impact: True also charges T1's participation impact (Y sigma sqrt(Q/ADV)) on top.
    learned_add_t1_impact: bool = False


class FillModelParams(BaseModel):
    """Probability of fill for passive child orders (simp/execution/fill_prob.py).

    ``always`` keeps SIMP's original behaviour (every posting fills) and leaves runs and replay
    hashes unchanged. The other models apply to T1 and T2 continuous trading; T0 ignores them."""

    model_config = ConfigDict(extra="forbid")
    model: Literal["always", "bmll_empirical", "queue", "surface"] = "always"
    passive_share: float = Field(0.45, ge=0.0, le=1.0)  # share of lit slices posted passively first
    level: int = Field(1, ge=1, le=5)  # book level of passive postings (1 = join the near touch)
    horizon_s: float = Field(60.0, gt=0.0, le=1800.0)  # how long a posting rests before cleanup
    unfilled: Literal["cross", "expire"] = "cross"  # what happens to the unfilled remainder
    trade_through: bool = True  # queue model: the far quote reaching the order fills it
    calibrate: bool = True  # queue model: fit theta to BMLL's FillProbability per day/side/level
    # BMLL's FillProbability counts cancelled orders as misses ("naive", checked on L3): convert it to the rate
    # for an order that stays; "stays" uses it as it is
    fp_definition: Literal["naive", "stays"] = "naive"
    # surface model: sha256 of a registered Lab-trained surface; None = the latest one, pinned when the run is submitted
    surface: str | None = None


class TimingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rule: TimingRule = TimingRule.EFFECTIVE_DATE
    decision_offset_sessions: int = Field(5, ge=1, le=20)
    initial_execution_offset: int = Field(1, ge=0, le=5)


class GeneratorConfig(BaseModel):
    """Phase 1 random multi-MIC order generator."""

    model_config = ConfigDict(extra="forbid")
    lam: float = 40.0
    pareto_alpha: float = 1.2
    min_participation: float = 0.0001
    max_participation: float = 0.25
    cost_min_bps: float = -5.0
    cost_max_bps: float = 25.0
    instruction_mix: dict[str, float] = {"VWAP_DAY": 0.5, "ARRIVAL": 0.3, "TARGET_CLOSE": 0.2}


# signal -> (rebalance sessions, lookback, skip, instruction, urgency, alpha half-life in days)
SIGNAL_DEFAULTS: dict[str, tuple[int, int, int, str, str, float]] = {
    "reversal": (5, 5, 0, "ARRIVAL", "HIGH", 3.0),  # last week's losers bounce: fast, urgent
    "momentum": (21, 252, 21, "VWAP_DAY", "MEDIUM", 60.0),  # 12-1 month winners: monthly
    "low_vol": (63, 252, 0, "TARGET_CLOSE", "LOW", 250.0),  # low trailing volatility: quarterly
    "high_52w": (21, 252, 0, "VWAP_DAY", "MEDIUM", 90.0),  # near the 52-week high: monthly
    "low_beta": (63, 252, 0, "TARGET_CLOSE", "LOW", 250.0),  # betting against beta: quarterly
    "residual_mom": (21, 126, 21, "VWAP_DAY", "MEDIUM", 90.0),  # stock-specific 6-1 trend: monthly
    "smooth_mom": (21, 126, 21, "VWAP_DAY", "MEDIUM", 90.0),  # trend built from many small days
    "anti_lottery": (21, 21, 0, "VWAP_DAY", "MEDIUM", 30.0),  # shun last month's jackpot names
    "buyback": (63, 126, 0, "TARGET_CLOSE", "LOW", 250.0),  # shrinking share count: quarterly
    "volume_premium": (21, 126, 0, "VWAP_DAY", "MEDIUM", 30.0),  # unusual attention: monthly
    "low_downside_beta": (63, 126, 0, "TARGET_CLOSE", "LOW", 250.0),  # falls less on down days
}
SIGNALS = tuple(SIGNAL_DEFAULTS)


class BookConfig(BaseModel):
    """One PM book (simp/strategies/books). Where its target weights come from, how they are
    turned into a portfolio, how it trades and what it tells the desk.

    * source ``index``: S&P 500 cap weights on the index calendar (the index fund through the book
      framework); ``file``: a model-portfolio CSV (date, permno or ticker, weight; 13F imports
      write one); ``signal``: a rule-based PM built from CRSP prices (reversal, momentum, low_vol).
    * construction (signal books): ``tilt`` tilts S&P weights toward the signal at an ex-ante
      tracking error of ``te_target_bps``, long-only; ``top`` holds the top ``quantile`` long;
      ``long_short`` is long the top and short the bottom quantile at ``gross_long`` / ``gross_short``
      (1.0/1.0 market neutral, 1.3/0.3 a 130/30). File books hold the file's signed weights.
    * ``sector_neutral`` (signal books): rank names within their sector and size each sector to its
      S&P weight, so the book's net sector weights match the index and its active return is stock
      selection, not sector bets.
    """

    model_config = ConfigDict(extra="forbid")
    book_id: str = Field("BOOK", pattern=r"^[A-Z0-9_]{1,24}$")
    name: str | None = None
    source: Literal["index", "file", "signal"] = "signal"
    signal: (
        Literal[
            "reversal",
            "momentum",
            "low_vol",
            "high_52w",
            "low_beta",
            "residual_mom",
            "smooth_mom",
            "anti_lottery",
            "buyback",
            "volume_premium",
            "low_downside_beta",
        ]
        | None
    ) = "momentum"
    sector_neutral: bool = False
    file: str | None = None
    file_sha256: str | None = None  # pinned when the run is submitted
    renormalize: bool = True  # file books: rescale after dropping names outside the universe
    construction: Literal["tilt", "top", "long_short"] = "tilt"
    weighting: Literal["cap", "equal"] = "cap"
    quantile: float = Field(0.2, gt=0.0, le=0.5)
    gross_long: float = Field(1.0, ge=0.0, le=3.0)
    gross_short: float = Field(0.0, ge=0.0, le=3.0)
    te_target_bps: float = Field(300.0, gt=0.0, le=2000.0)
    max_weight: float = Field(0.05, gt=0.0, le=1.0)
    lookback_sessions: int | None = Field(None, ge=2, le=504)
    skip_sessions: int | None = Field(None, ge=0, le=63)
    rebalance_sessions: int | None = Field(None, ge=1, le=252)
    no_trade_band_bps: float = Field(0.0, ge=0.0, le=500.0)  # skip weight changes smaller than this
    max_turnover: float | None = Field(None, gt=0.0, le=4.0)  # one-way, share of NAV per rebalance
    min_ticket_usd: float = Field(0.0, ge=0.0)
    instruction: Instruction | None = None
    urgency: Urgency | None = None
    alpha_half_life_days: float | None = Field(None, gt=0.0, le=2520.0)
    exec_lag_sessions: int = Field(1, ge=1, le=5)
    borrow_bps: float = Field(30.0, ge=0.0, le=5000.0)  # annual stock-borrow fee on short value
    aum_share: float = Field(1.0, gt=0.0, le=1.0)  # multi_book: this book's share of the fund

    @model_validator(mode="after")
    def check(self) -> BookConfig:
        if self.source == "signal" and self.signal is None:
            raise ValueError(f"a signal book needs signal: one of {', '.join(SIGNALS)}")
        if self.source == "file" and not self.file:
            raise ValueError("a file book needs file (a model-portfolio CSV)")
        if self.sector_neutral and self.source != "signal":
            raise ValueError("sector_neutral applies to signal books only")
        if self.source == "signal":
            if self.construction == "long_short" and self.gross_short <= 0:
                raise ValueError("long_short needs gross_short > 0")
            if self.construction != "long_short" and self.gross_short > 0:
                raise ValueError("gross_short applies to construction long_short only")
            if self.construction == "tilt" and self.gross_long != 1.0:
                raise ValueError("tilt books are fully invested long-only (gross_long 1.0)")
        if self.gross_long - self.gross_short > 1.0 + 1e-9:
            raise ValueError("net exposure (gross_long - gross_short) above 1 would borrow cash")
        return self

    def defaults(self) -> tuple[int, int, int, str, str, float | None]:
        if self.source == "signal" and self.signal:
            reb, lb, sk, ins, urg, hl = SIGNAL_DEFAULTS[self.signal]
        elif self.source == "index":
            reb, lb, sk, ins, urg, hl = 63, 0, 0, "TARGET_CLOSE", "MEDIUM", None
        else:
            reb, lb, sk, ins, urg, hl = 1, 0, 0, "VWAP_DAY", "MEDIUM", None
        return (
            self.rebalance_sessions or reb,
            self.lookback_sessions or lb,
            sk if self.skip_sessions is None else self.skip_sessions,
            str(self.instruction or ins),
            str(self.urgency or urg),
            self.alpha_half_life_days if self.alpha_half_life_days is not None else hl,
        )


class RunConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = "S&P 500 index fund"
    fund_id: str = "SP500_INDEX"
    strategy: Literal["index_replication", "synthetic_generator", "active_book", "multi_book"] = (
        "index_replication"
    )
    books: list[BookConfig] = Field(default_factory=list)  # active_book: one; multi_book: two or more
    paper: bool = True  # also run the costless paper portfolio (analytics only; not in the hash)
    seed: int = 42
    window: Window = Window()
    initial_aum: float = 10_000_000_000.0
    initial_unit_nav: float = 100.0
    fee_bps: float = 3.0  # annual management fee
    timing: TimingConfig = TimingConfig()
    flows: FlowConfig = FlowConfig()
    execution_model: ExecutionModel = ExecutionModel.T1
    cost: CostModelParams = CostModelParams()
    fill: FillModelParams = FillModelParams()
    desk_policy: str = "default"
    # uniform: every broker executes alike (only commission differs); profiles: each broker's
    # execution quality from simp/desk/reference.py (BROKER_QUALITY)
    broker_quality: Literal["uniform", "profiles"] = "uniform"
    benchmark: Literal["CRSP_VWRETD", "SP500_TR"] = "CRSP_VWRETD"
    exclusion_policy: Literal["exclude_securities", "keep_securities"] = "exclude_securities"
    unmapped_policy: Literal["exclude", "stop"] = "exclude"
    provisional_dividends: bool = True
    generator: GeneratorConfig = GeneratorConfig()
    data_snapshot: str | None = None  # manifest-set hash; None = resolve at submit and pin
    study_id: str | None = None
    study_step: int | None = None
    label: str | None = None

    @model_validator(mode="after")
    def check(self) -> RunConfig:
        if self.initial_aum <= 0:
            raise ValueError("initial_aum must be positive")
        if self.strategy == "synthetic_generator" and self.execution_model == ExecutionModel.T0:
            raise ValueError("the Phase 1 generator prices around VWAP; use T1 or T2, not T0")
        if self.cost.model == "learned" and self.execution_model not in (
            ExecutionModel.T1,
            ExecutionModel.T2,
        ):
            raise ValueError(
                "a learned cost model is charged by T1 (as each order's cost) or T2 (as the depth cost beyond the "
                "touch, on top of the real minute prices); T0 fills everything at the close"
            )
        if self.fill.model != "always" and self.execution_model == ExecutionModel.T0:
            raise ValueError(
                "fill models apply to T1 and T2 continuous trading; T0 fills everything at the close"
            )
        if self.strategy == "active_book" and len(self.books) != 1:
            raise ValueError("active_book runs one book (books: [ ... ]); use multi_book for several")
        if self.strategy == "multi_book":
            if len(self.books) < 2:
                raise ValueError("multi_book needs two or more books")
            if abs(sum(b.aum_share for b in self.books) - 1.0) > 1e-6:
                raise ValueError("multi_book aum_share values must sum to 1")
        if self.strategy in ("index_replication", "synthetic_generator") and self.books:
            raise ValueError(f"{self.strategy} takes no books")
        ids = [b.book_id for b in self.books]
        if len(set(ids)) != len(ids):
            raise ValueError("book_id values must be unique")
        return self

    def canonical_json(self) -> str:
        data: dict[str, Any] = self.model_dump(
            mode="json", exclude={"study_id", "study_step", "label", "paper"}
        )
        if self.fill == FillModelParams():  # configs from before fill models keep their hash
            data.pop("fill")
        if not self.books:  # configs from before PM books keep their hash
            data.pop("books")
        for b in data.get("books", []):  # ... and books from before sector-neutral construction
            if not b.get("sector_neutral"):
                b.pop("sector_neutral", None)
        if self.broker_quality == "uniform":  # ... and from before broker profiles
            data.pop("broker_quality")
        if self.cost.model == "formula":  # ... and from before learned cost models
            for k in ("model", "learned", "learned_sha", "learned_add_t1_impact"):
                data["cost"].pop(k, None)
        return json.dumps(data, sort_keys=True, separators=(",", ":"))

    def config_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()


PRESETS: dict[str, dict[str, Any]] = {
    "handoff_replay": {
        "name": "Handoff replay (T0, handoff timing, no flows)",
        "timing": {"rule": "HANDOFF"},
        "execution_model": "T0",
        "flows": FlowConfig.from_preset("none").model_dump(),
        "fee_bps": 0.0,
    },
    "index_t1_flows": {"name": "S&P 500 index fund, T1 costs, flows"},
    "index_t0_effective": {
        "name": "S&P 500 index fund, T0, effective-date timing",
        "execution_model": "T0",
        "flows": FlowConfig.from_preset("none").model_dump(),
        "fee_bps": 0.0,
    },
    "active_momentum": {
        "broker_quality": "profiles",
        "name": "Momentum PM, S&P tilt at 300 bps tracking error",
        "fund_id": "ACTIVE_BOOK",
        "strategy": "active_book",
        "books": [{"book_id": "MOM", "source": "signal", "signal": "momentum"}],
    },
    "active_reversal_ls": {
        "broker_quality": "profiles",
        "name": "Short-term reversal PM, market neutral long-short",
        "fund_id": "ACTIVE_BOOK",
        "strategy": "active_book",
        "books": [
            {
                "book_id": "REV",
                "source": "signal",
                "signal": "reversal",
                "construction": "long_short",
                "gross_long": 1.0,
                "gross_short": 1.0,
                "weighting": "equal",
                "no_trade_band_bps": 5.0,
            }
        ],
    },
    "active_low_vol": {
        "broker_quality": "profiles",
        "name": "Low-volatility PM, top quintile long-only",
        "fund_id": "ACTIVE_BOOK",
        "strategy": "active_book",
        "books": [{"book_id": "LOWVOL", "source": "signal", "signal": "low_vol", "construction": "top"}],
    },
    "active_130_30": {
        "broker_quality": "profiles",
        "name": "Momentum 130/30",
        "fund_id": "ACTIVE_BOOK",
        "strategy": "active_book",
        "books": [
            {
                "book_id": "MOM130",
                "source": "signal",
                "signal": "momentum",
                "construction": "long_short",
                "gross_long": 1.3,
                "gross_short": 0.3,
            }
        ],
    },
    "index_via_books": {
        "name": "S&P 500 index fund through the book framework (known answer)",
        "fund_id": "ACTIVE_BOOK",
        "strategy": "active_book",
        "books": [{"book_id": "INDEX", "source": "index", "signal": None}],
    },
    "multi_pm_platform": {
        "broker_quality": "profiles",
        "name": "Multi-PM platform: index, momentum, reversal, low vol on one desk",
        "fund_id": "MULTI_PM",
        "strategy": "multi_book",
        "books": [
            {"book_id": "INDEX", "source": "index", "signal": None, "aum_share": 0.4},
            {"book_id": "MOM", "source": "signal", "signal": "momentum", "aum_share": 0.25},
            {
                "book_id": "REV",
                "source": "signal",
                "signal": "reversal",
                "construction": "long_short",
                "gross_long": 1.0,
                "gross_short": 1.0,
                "weighting": "equal",
                "no_trade_band_bps": 5.0,
                "aum_share": 0.15,
            },
            {
                "book_id": "LOWVOL",
                "source": "signal",
                "signal": "low_vol",
                "construction": "top",
                "aum_share": 0.2,
            },
        ],
    },
    # Every PM keeps the S&P's sector weights and only picks stocks inside sectors, at a different
    # horizon each: a week (reversal), a month (52-week high, momentum), a quarter (low beta).
    # Reversal and momentum are both 130/30 and disagree about many of the same names, so the
    # shared desk crosses a lot of their trades. The index core carries the rest of the fund.
    "multi_pm_sector_neutral": {
        "broker_quality": "profiles",
        "desk_policy": "pm_books",
        "name": "Multi-PM stock pickers: sector-neutral pods on one desk",
        "fund_id": "MULTI_PM",
        "strategy": "multi_book",
        "books": [
            {"book_id": "CORE", "source": "index", "signal": None, "aum_share": 0.35},
            {
                "book_id": "REV_SN",
                "source": "signal",
                "signal": "reversal",
                "sector_neutral": True,
                "construction": "long_short",
                "gross_long": 1.3,
                "gross_short": 0.3,
                "weighting": "equal",
                "no_trade_band_bps": 5.0,
                "aum_share": 0.15,
            },
            {
                "book_id": "H52_SN",
                "source": "signal",
                "signal": "high_52w",
                "sector_neutral": True,
                "te_target_bps": 250.0,
                "aum_share": 0.20,
            },
            {
                "book_id": "MOM_SN",
                "source": "signal",
                "signal": "momentum",
                "sector_neutral": True,
                "construction": "long_short",
                "gross_long": 1.3,
                "gross_short": 0.3,
                "aum_share": 0.15,
            },
            {
                "book_id": "BAB_SN",
                "source": "signal",
                "signal": "low_beta",
                "sector_neutral": True,
                "construction": "top",
                "max_turnover": 0.5,
                "aum_share": 0.15,
            },
        ],
    },
    "phase1_generator": {
        "name": "Phase 1 random order generator",
        "fund_id": "SYNTH_GENERATOR",
        "strategy": "synthetic_generator",
        "window": {"bootstrap": "2026-01-02", "start": "2026-01-05", "end": "2026-03-31"},
        "flows": FlowConfig.from_preset("none").model_dump(),
        "fee_bps": 0.0,
    },
}


def preset(name: str, **overrides: Any) -> RunConfig:
    base = dict(PRESETS[name])
    base.update(overrides)
    return RunConfig.model_validate(base)
