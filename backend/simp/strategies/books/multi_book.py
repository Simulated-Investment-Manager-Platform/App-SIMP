"""Several PM books in one fund, sharing one desk.

Each book is an ``ActiveBook`` bound to a ``SleeveView``: the engine as that book sees it, with
the book's own positions, cash, NAV, investor-flow share and pending orders. Everything else
(market data, the order chain, the calendar, the desk) is the shared engine. The engine keeps the
fund ledger and a sub-ledger per book (``Sleeve``), and checks every session that the books add up
to the fund to the cent and the share.

Sharing one desk is where the books interact: opposite orders in the same name on the same day
cross internally at the close (netting); same-side orders in one closing auction add to each
other's auction impact; the fund's cash check scales every book's buys together.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np

from simp.config.run_config import BookConfig
from simp.domain.enums import side_sign
from simp.domain.records import PmOrder
from simp.strategies.books.active_book import ActiveBook

if TYPE_CHECKING:
    from simp.runs.engine import Engine


@dataclass
class Sleeve:
    """A book's sub-ledger. ``cost`` is the signed cost basis of each position at average cost
    (USD; negative for shorts), so realised P&L books on every trade that reduces a position and
    unrealised P&L is market value minus cost. Per session: net P&L = realised + change in
    unrealised + income - explicit costs - fees - borrow (``tests/test_books.py`` checks it)."""

    book_id: str
    pos: np.ndarray
    cash: float
    nav: float  # last close
    borrow_bps: float
    flow_today: float = 0.0
    fees_today: float = 0.0
    borrow_today: float = 0.0
    costs_today: float = 0.0
    turnover_today: float = 0.0
    realised_today: float = 0.0
    income_today: float = 0.0
    cost: np.ndarray = field(default_factory=lambda: np.zeros(0))
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.cost.shape != self.pos.shape:
            self.cost = np.zeros(self.pos.shape)

    def value(self, close: np.ndarray) -> float:
        return float(self.cash + np.dot(self.pos, close))

    def trade(self, j: int, q: float, px: float) -> None:
        """Average-cost book-keeping for ``q`` shares at ``px``; call before ``pos`` changes."""
        p = float(self.pos[j])
        if p == 0 or (p > 0) == (q > 0):
            self.cost[j] += q * px
            return
        closing = math.copysign(min(abs(q), abs(p)), q)
        avg = self.cost[j] / p
        self.realised_today += -closing * (px - avg)
        rest = q - closing
        self.cost[j] = rest * px if p + closing == 0 else self.cost[j] + closing * avg

    def exit(self, j: int, px: float) -> None:
        """The whole position leaves at ``px`` (delisting); call before ``pos`` is zeroed."""
        self.realised_today += float(self.pos[j]) * px - self.cost[j]
        self.cost[j] = 0.0

    def resize(self, j: int, unrounded: float, whole: float, px: float) -> None:
        """A split: cost carries over to the new shares, and the fraction paid as cash in lieu at
        ``px`` is a sale of that share of the cost basis."""
        if unrounded == 0:
            return
        sold = (unrounded - whole) / unrounded
        self.realised_today += (unrounded - whole) * px - self.cost[j] * sold
        self.cost[j] *= 1 - sold

    def unrealised(self, close: np.ndarray) -> float:
        held = self.pos != 0
        return float(np.dot(self.pos[held], close[held]) - self.cost[held].sum())


class _Cash:
    """What a book reads from ``e.ledger``: its liquid cash (receivables and payables included)."""

    def __init__(self, s: Sleeve) -> None:
        self.cash, self.recv, self.pay = s.cash, 0.0, 0.0


class _SleeveList(list):  # type: ignore[type-arg]
    """A book's pending orders for one session; removing one removes it from the engine too."""

    def __init__(self, items: list[PmOrder], base: list[PmOrder]) -> None:
        super().__init__(items)
        self._base = base

    def remove(self, o: PmOrder) -> None:
        super().remove(o)
        self._base.remove(o)


class SleeveView:
    def __init__(self, engine: Engine, sleeve: Sleeve) -> None:
        self._e, self._s = engine, sleeve

    def __getattr__(self, name: str) -> Any:
        return getattr(self._e, name)

    @property
    def pos(self) -> np.ndarray:
        return self._s.pos

    @property
    def nav(self) -> float:
        return self._s.nav

    @property
    def ledger(self) -> _Cash:
        return _Cash(self._s)

    @property
    def today_flow(self) -> float:
        return self._s.flow_today

    @property
    def pending_pm(self) -> dict[int, _SleeveList]:
        bid = self._s.book_id
        return {
            xi: _SleeveList([o for o in orders if o.book_id == bid], orders)
            for xi, orders in self._e.pending_pm.items()
        }

    def projected_holdings(self, exec_i: int) -> np.ndarray:
        h = self._s.pos.copy()
        bid = self._s.book_id
        for xi, orders in self._e.pending_pm.items():
            if xi <= exec_i:
                for o in orders:
                    if o.book_id == bid:
                        h[self._e.md.j(o.permno)] += (
                            side_sign(o.side) * o.quantity * o.quantity_adjustment_factor
                        )
        return h


class MultiBook:
    name = "multi_book"
    version = "1.0"

    def __init__(self, books: list[BookConfig]) -> None:
        self.books = [ActiveBook(b) for b in books]

    def bind(self, e: Engine) -> None:
        assert e.sleeves is not None  # noqa: S101 - the engine builds sleeves for multi_book
        for b in self.books:
            b.bind(SleeveView(e, e.sleeves[b.book.book_id]))  # type: ignore[arg-type]
        self.event_days = self.books[0].event_days

    def initial(self, i: int) -> list[PmOrder]:
        return [o for b in self.books for o in b.initial(i)]

    def morning(self, i: int) -> list[PmOrder]:
        return [o for b in self.books for o in b.morning(i)]

    def evening(self, i: int) -> list[PmOrder]:
        return [o for b in self.books for o in b.evening(i)]
