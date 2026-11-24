"""Stub of bmll2.simulation (test double): an event clock, a static book and probe fills at random times."""
import heapq as _hq
import itertools as _it
import random as _random
from enum import Enum as _Enum


class TimeInForce(_Enum):
    GTC = 1
    GTA = 3


class _Clock:
    def __init__(self):
        self.reset()

    def reset(self):
        self._now, self._q, self._n = 0, [], _it.count()

    def call_at(self, when, fn):
        _hq.heappush(self._q, (int(when), next(self._n), fn))

    def now(self):
        return self._now

    def run(self):
        while self._q:
            self._now, _, fn = _hq.heappop(self._q)
            fn()


time = _Clock()


class _Book:
    def as_dict(self):
        from bmll2 import Side

        return {Side.bid: {100.00: {"a": 300}, 99.99: {"b": 500}, 99.98: {"c": 800}},
                Side.ask: {100.01: {"d": 300}, 100.02: {"e": 500}, 100.03: {"f": 800}}}


class PriceTimeMatchingEngine:
    def __init__(self, id, tick_size_rule, *a, **k):
        self.id, self.book = id, _Book()


class StaticNetwork:
    pass


class MarketDataManager:
    def __init__(self, exchange, network, book_builder=None):
        pass


class HistoricalActor:
    @classmethod
    def from_normalised_security(cls, sec, exchange, *a, **k):
        return cls()


class _Order:
    def __init__(self, order_id, side, price, size):
        self.order_id, self.side, self.price, self.size = order_id, side, price, size


class _Trade:
    def __init__(self, size):
        self.size = size


class Strategy:
    _ids = _it.count(1)

    def __init__(self, sid, network, exchange, market_data):
        self._rng = _random.Random(5)

    def create_limit_order(self, side, price, size, time_in_force=None, peak_size=0):
        return _Order(f"P{next(Strategy._ids)}", side, price, size)

    def send_new_order(self, order):
        level = {100.00: 1, 99.99: 2, 99.98: 3, 100.01: 1, 100.02: 2, 100.03: 3}.get(round(order.price, 2), 3)
        if self._rng.random() < 0.7 / level:  # fills sooner and more often near the touch
            t = time.now() + int(self._rng.uniform(1, 200) * 1e9)
            time.call_at(t, lambda o=order: self.order_filled(o, _Trade(o.size)))

    def send_cancel_order(self, order):
        pass

    def order_filled(self, order, trade):
        pass

    def new_order_rejected(self, order, reason):
        pass
