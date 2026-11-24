"""A PM book: target weights from a source, turned into PM orders the desk can act on.

The book reuses the index fund's machinery (corporate-action exits, investor flows, exclusions,
look-ahead guard) from ``IndexReplication`` and replaces the rebalance:

    target shares  = sign(w) floor(|investable NAV x w / price|), w signed (shorts allowed)
    no-trade band  weight changes smaller than ``no_trade_band_bps`` are skipped (exits never are)
    turnover cap   if one-way turnover (sum |dw| / 2) exceeds ``max_turnover``, every non-exit trade
                   is scaled down to fit
    min ticket     trades under ``min_ticket_usd`` are dropped

Each PM order carries the book's instruction, urgency and alpha half-life (BookConfig.defaults),
so the desk policy can route by them (``when: {urgency: [HIGH]}``, ``max_half_life_days``).

Sources: ``index`` keeps IndexReplication's calendar and cap weights exactly (the known-answer
check: with no band, cap or ticket it reproduces the index fund); ``file`` reads a model-portfolio
CSV; ``signal`` builds weights from CRSP prices (construct.py).
"""

from __future__ import annotations

import hashlib
import math
from datetime import date, time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from simp.accounting.calendar import ny_ts
from simp.config.run_config import BookConfig
from simp.domain.enums import Instruction, Reason, Urgency
from simp.domain.records import Decision, PmOrder, TargetWeight
from simp.errors import ConfigError
from simp.strategies.books.construct import build
from simp.strategies.index_replication import IndexReplication

if TYPE_CHECKING:
    from simp.runs.engine import Engine


def resolve_book_file(path: str) -> Path:
    p = Path(path).expanduser()
    if p.is_absolute() or p.exists():
        return p
    from simp.settings import get_settings

    return Path(get_settings().lake_root) / "books" / path


def file_sha256(path: str) -> str:
    return hashlib.sha256(resolve_book_file(path).read_bytes()).hexdigest()


def load_book_file(path: str) -> list[tuple[date, dict[str, float]]]:
    """Model-portfolio CSV -> [(available date, {permno or ticker: weight})], by date.

    Columns: ``available_from`` (or ``date``), ``permno`` or ``ticker``, ``weight`` (signed
    fraction of NAV). Rows for one date are the whole portfolio from that date on."""
    import polars as pl

    df = pl.read_csv(resolve_book_file(path), try_parse_dates=True, infer_schema_length=None)
    cols = set(df.columns)
    dcol = "available_from" if "available_from" in cols else "date"
    if dcol not in cols or "weight" not in cols or not ({"permno", "ticker"} & cols):
        raise ConfigError(
            f"book file {path}: needs columns available_from (or date), permno or ticker, and weight"
        )
    key = "permno" if "permno" in cols else "ticker"
    out: dict[date, dict[str, float]] = {}
    for d, k, w in df.select(dcol, key, "weight").iter_rows():
        if d is None or k is None or w is None:
            continue
        dd = d if isinstance(d, date) else date.fromisoformat(str(d)[:10])
        out.setdefault(dd, {})
        out[dd][str(k).upper()] = out[dd].get(str(k).upper(), 0.0) + float(w)
    return sorted(out.items())


class ActiveBook(IndexReplication):
    name = "active_book"
    version = "1.0"

    def __init__(self, book: BookConfig) -> None:
        self.book = book
        self.allow_short = book.gross_short > 0 or book.source == "file"
        self.book_flags: dict[str, int] = {}
        self.build_info: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ set-up
    def bind(self, e: Engine) -> None:
        super().bind(e)  # index calendar, exclusions, corporate actions (event_days stay market-wide)
        b = self.book
        self.rebalance, _, _, self.instruction, self.urgency, self.half_life = b.defaults()
        self.schedule: dict[int, int] = {}  # decision session -> execution session
        self.file_rows: list[tuple[int, dict[str, float]]] = []
        if b.source == "index":
            return
        self.quarterly, self.offcycle = {}, {}  # the index calendar does not drive this book
        md = e.md
        if b.source == "signal":
            d = e.i0 + self.rebalance
            while d + b.exec_lag_sessions <= e.i1:
                self.schedule[d] = d + b.exec_lag_sessions
                d += self.rebalance
        else:
            if b.file_sha256 and file_sha256(str(b.file)) != b.file_sha256:
                raise ConfigError(f"book file {b.file} changed since the run was submitted (sha256 mismatch)")
            for day, wmap in load_book_file(str(b.file)):
                try:
                    di = md.cal.index(md.cal.on_or_after(day))
                except (KeyError, ValueError):
                    continue
                self.file_rows.append((di, wmap))
                if e.i0 < di and di + b.exec_lag_sessions <= e.i1:
                    self.schedule[di] = di + b.exec_lag_sessions
            self.by_ticker = {t.upper(): j for j, t in enumerate(md.tickers)}

    def _flag(self, name: str) -> None:
        self.book_flags[name] = self.book_flags.get(name, 0) + 1

    # ------------------------------------------------------------------ orders
    def _order(
        self,
        decision: Decision,
        j: int,
        qty: float,
        reason: str,
        price: float,
        exec_i: int,
        instruction: str = Instruction.TARGET_CLOSE,
        ts: Any = None,
        source: Any = None,
    ) -> PmOrder:
        kw: dict[str, Any] = {} if source is None else {"source": source}
        o = super()._order(decision, j, qty, reason, price, exec_i, instruction, ts, **kw)
        o.book_id = self.book.book_id
        o.created_by = f"{self.name}@{self.version}:{self.book.book_id}"
        if self.book.source != "index" and reason not in (
            Reason.CORP_ACTION,
            Reason.SUBSCRIPTION,
            Reason.REDEMPTION,
            Reason.CASH_SWEEP,
        ):
            o.instruction = self.instruction
            o.urgency = self.urgency
            o.alpha_half_life_days = self.half_life
        return o

    # ------------------------------------------------------------------ targets
    def universe(self, i: int, excl: dict[int, str]) -> np.ndarray:
        md = self.e.md
        u = md.member[i] & md.mapped & np.isfinite(md.prc[i]) & (np.nan_to_num(md.prc[i]) > 0)
        for j in excl:
            u[j] = False
        out: np.ndarray = u
        return out

    def target(self, i: int, excl: dict[int, str]) -> tuple[np.ndarray, str]:
        """Signed target weights at decision session ``i`` and their source label."""
        md, b = self.e.md, self.book
        u = self.universe(i, excl)
        if b.source == "signal":
            built = build(md, i, b, u)
            for f in built.flags:
                self._flag(f)
            self.build_info.append({"date": str(md.sessions[i]), **built.info, "flags": built.flags})
            return built.weights, f"SIGNAL:{b.signal}:{b.construction}"
        rows = [wm for di, wm in self.file_rows if di <= i]
        w = np.zeros(md.N)
        if not rows:
            return w, "FILE"
        gross_in = dropped = 0.0
        for k, wt in rows[-1].items():
            gross_in += abs(wt)
            j = md.pos.get(int(k)) if k.isdigit() else self.by_ticker.get(k)
            if j is None or not u[j]:
                dropped += abs(wt)
                continue
            w[j] += wt
        if dropped:
            self._flag("FILE_WEIGHT_OUTSIDE_UNIVERSE")
        if b.renormalize and gross_in > 0 and np.abs(w).sum() > 0:
            w *= gross_in / np.abs(w).sum()
        self.build_info.append(
            {
                "date": str(md.sessions[i]),
                "gross": gross_in,
                "dropped": dropped,
                "names": float((w != 0).sum()),
            }
        )
        return w, "FILE"

    def _rebalance(self, i: int, exec_i: int, kind: str) -> list[PmOrder]:
        e, b = self.e, self.book
        md = e.md
        md.guard(i)
        excl = self.excluded(i)
        w, label = self.target(i, excl)
        if not np.isfinite(w).all():
            w = np.nan_to_num(w)
        holdings = e.projected_holdings(exec_i)
        nav = e.nav
        px = md.prc[i]
        d = self._decision(i, kind, exec_i)
        d.target_weights_ref = d.decision_id
        for j in np.flatnonzero((w != 0) | (holdings != 0)):
            e.target_weights.append(
                TargetWeight(
                    e.run_id,
                    d.decision_id,
                    int(md.permnos[j]),
                    float(w[j]),
                    f"{b.book_id}:{label}"[:32],
                    bool(int(j) in excl),
                    excl.get(int(j)),
                )
            )
        self.target_by_exec[exec_i] = w
        investable = nav * (1 - e.cfg.flows.cash_buffer_bps / 1e4)
        ok = np.isfinite(px) & (px > 0)
        safe = np.where(ok, px, 1.0)
        raw = np.where(ok, investable * w / safe, 0.0)
        tgt = np.sign(raw) * np.floor(np.abs(raw))
        dq = np.where(ok, tgt - holdings, 0.0)
        forced = ok & (tgt == 0) & (holdings != 0)
        dw = np.abs(dq) * np.where(ok, px, 0.0) / nav if nav > 0 else np.zeros(md.N)
        trade = (dq != 0) & ok
        if b.no_trade_band_bps > 0:
            small = trade & ~forced & (dw < b.no_trade_band_bps / 1e4)
            if small.any():
                self._flag("BAND_SKIPPED")
            trade &= ~small
        if b.max_turnover is not None:
            one_way = float(dw[trade].sum()) / 2
            if one_way > b.max_turnover:
                free = trade & ~forced
                room = max(b.max_turnover - float(dw[trade & forced].sum()) / 2, 0.0)
                k = room / (float(dw[free].sum()) / 2) if dw[free].sum() > 0 else 0.0
                dq = np.where(free, np.trunc(dq * min(k, 1.0)), dq)
                trade = (dq != 0) & ok
                self._flag("TURNOVER_CAPPED")
        if b.min_ticket_usd > 0:
            tiny = trade & ~forced & (np.abs(dq) * np.where(ok, px, 0.0) < b.min_ticket_usd)
            trade &= ~tiny
        out = []
        for j in np.flatnonzero(trade):
            q = float(dq[j])
            if kind == "INITIAL":
                reason = Reason.INITIAL
            elif tgt[j] == 0 and int(j) in excl:
                reason = Reason.CORP_ACTION
            elif tgt[j] == 0:
                reason = Reason.EXIT
            elif holdings[j] == 0:
                reason = Reason.ENTRY
            else:
                reason = Reason.REBALANCE
            out.append(self._order(d, int(j), q, reason, float(px[j]), exec_i))
        return out

    # ------------------------------------------------------------------ hooks
    def initial(self, i: int) -> list[PmOrder]:
        if self.book.source == "index":
            return super().initial(i)
        e = self.e
        xi = min(i + e.cfg.timing.initial_execution_offset, e.i1)
        if self.book.source == "file" and not any(di <= i for di, _ in self.file_rows):
            return []  # the model portfolio starts later: cash until its first date
        return self._rebalance(i, xi, "INITIAL")

    def evening(self, i: int) -> list[PmOrder]:
        if self.book.source == "index":
            return super().evening(i)
        self._ca_exits(i)
        if i in self.schedule:
            return self._rebalance(i, self.schedule[i], "REBALANCE")
        return []

    def morning(self, i: int) -> list[PmOrder]:
        """Long-only fully invested books use the index fund's cash logic; any other book (shorts,
        net exposure below 1) invests only the day's investor flow, in its target proportions."""
        past = [k for k in self.target_by_exec if k <= i]
        w = self.target_by_exec[max(past)] if past else None
        if self.book.source == "index" or w is None or ((w >= 0).all() and abs(float(w.sum()) - 1.0) < 1e-6):
            return super().morning(i)
        e = self.e
        md, fc = e.md, e.cfg.flows
        flow = e.today_flow
        if not fc.enabled or not flow:
            return []
        md.guard(i - 1)
        px = e.prior_close(i)
        invest = flow * (1 - fc.cash_buffer_bps / 1e4)
        min_ticket = max(fc.min_ticket_usd, fc.min_ticket_nav_bps / 1e4 * e.nav)
        excl = self.excluded(i - 1)
        reason = Reason.SUBSCRIPTION if flow > 0 else Reason.REDEMPTION
        ts = ny_ts(md.sessions[i], time(9, 0))
        d = self._decision(i - 1, f"FLOW_{reason}", i, ts=ts)
        out = []
        for j in np.flatnonzero(w != 0):
            p = float(px[j])
            if int(j) in excl or not math.isfinite(p) or p <= 0:
                continue
            value = invest * float(w[j])  # inflows buy longs and add to shorts; outflows unwind both
            q = math.floor(abs(value) / p)
            if abs(value) >= min_ticket and q > 0:
                out.append(self._order(d, int(j), math.copysign(q, value), reason, p, i, ts=ts))
        return out


def urgency_rank(u: str) -> int:
    return {Urgency.LOW: 0, Urgency.MEDIUM: 1, Urgency.HIGH: 2}.get(Urgency(u), 1)
