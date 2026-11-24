"""Stub of the Lab's bmll2 for notebook 02 (test double): a small price-time book generates L3."""
__version__ = "stub-02"
import numpy as _np, pandas as _pd

def ticker_references(mic):
    return _pd.DataFrame({"exchange_ticker": ["AAPL", "KO"], "bb_ticker": ["AAPL", "KO"],
                          "bigi": ["BBG_AAPL_" + mic, "BBG_KO_" + mic], "security_type": ["Common Stock"] * 2})

def available_market_data(bigis, s, e):
    return _pd.DataFrame({"date": [s] * len(bigis), "bigi": list(bigis), "feed": ["L3"] * len(bigis)})

def _simulate(seed, day, n_events=60_000):
    rng = _np.random.default_rng(seed)
    t = _pd.Timestamp(f"{day} 13:30:00", tz="UTC")  # 09:30 New York (EDT)
    span = 23_400.0
    times = _np.sort(rng.uniform(-60, span + 30, n_events))
    mid = 100.0
    book = {"BID": {}, "ASK": {}}  # price -> list of [id, size]
    live = {}
    rows, nid = [], 0
    def best(side):
        lv = book[side]
        return (max(lv) if side == "BID" else min(lv)) if lv else _np.nan
    def bb(): 
        b, a = best("BID"), best("ASK")
        return b, a, sum(s for _, s in book["BID"].get(b, [])) if b == b else 0, sum(s for _, s in book["ASK"].get(a, [])) if a == a else 0
    for x in times:
        ts = t + _pd.Timedelta(seconds=float(x))
        u = rng.random()
        if u < 0.55 or not live:  # insert
            side = "BID" if rng.random() < 0.5 else "ASK"
            lvl = rng.integers(0, 5)
            ref = best(side)
            if ref != ref:
                ref = round(mid - 0.01, 2) if side == "BID" else round(mid + 0.01, 2)
            px = round(ref - 0.01 * lvl, 2) if side == "BID" else round(ref + 0.01 * lvl, 2)
            opp = best("ASK" if side == "BID" else "BID")
            if opp == opp and ((side == "BID" and px >= opp) or (side == "ASK" and px <= opp)):
                px = round(opp - 0.01, 2) if side == "BID" else round(opp + 0.01, 2)
            sz = int(rng.choice([100, 100, 200, 300, 500]))
            nid += 1; oid = f"O{nid}"
            book[side].setdefault(px, []).append([oid, sz]); live[oid] = (side, px)
            levels = sorted(book[side], reverse=(side == "BID"))
            b, a, bs, as_ = bb()
            ahead = sum(s_ for o_, s_ in book[side][px][:-1])
            rows.append([ts, side, px, sz, oid, "", "INSERT", _np.nan, 0, False, 0, levels.index(px) + 1, b, a, bs, as_, ahead])
        elif u < 0.85:  # cancel a random live order
            oid = list(live)[rng.integers(0, len(live))]
            side, px = live.pop(oid)
            q = book[side][px]; i = [k for k, (o, _) in enumerate(q) if o == oid][0]; sz = q[i][1]; q.pop(i)
            if not q: del book[side][px]
            b, a, bs, as_ = bb()
            rows.append([ts, side, _np.nan, 0, "", oid, "REMOVE", px, sz, False, 0, 0, b, a, bs, as_, 0])
        else:  # marketable order hits the best of one side, FIFO
            side = "BID" if rng.random() < 0.5 else "ASK"
            px = best(side)
            if px != px: continue
            want = int(rng.choice([100, 200, 400]))
            q = book[side][px]
            while want > 0 and q:
                oid, sz = q[0]
                take = min(sz, want); want -= take
                if take == sz:
                    q.pop(0); live.pop(oid, None)
                    b, a, bs, as_ = bb()
                    rows.append([ts, side, _np.nan, 0, "", oid, "REMOVE", px, sz, True, take, 0, b, a, bs, as_, 0])
                else:
                    q[0][1] = sz - take
                    b, a, bs, as_ = bb()
                    rows.append([ts, side, px, sz - take, oid, oid, "UPDATE", px, sz, True, take, 1, b, a, bs, as_, 0])
            if not q: del book[side][px]
            mid += rng.normal(0, 0.003)
    cols = ["event_timestamp", "side", "price", "size", "order_id", "old_order_id", "lob_action", "old_price", "old_size",
            "order_executed", "execution_size", "price_level", "best_bid_price", "best_ask_price", "best_bid_size", "best_ask_size", "size_ahead"]
    return _pd.DataFrame(rows, columns=cols)

class _MD:
    def __init__(self, bigi, day): self.bigi, self.day = bigi, day
    def incremental_book_L3(self): return _simulate(abs(hash(self.bigi + self.day)) % 2**31, self.day)
    def close(self): pass

class NormalisedSecurity:
    def __init__(self, bigi, day): self.bigi, self.day = bigi, day
    @classmethod
    def from_bigi(cls, bigi, day): return cls(bigi, day)
    def market_data(self, feed=None): return _MD(self.bigi, self.day)

Security = NormalisedSecurity


from enum import Enum as _Enum


class Side(_Enum):
    bid = 0
    ask = 1


# ---- BMLL user storage (put_file / get_file / list_files / create_folder) backed by a local folder
import os as _os
import shutil as _shutil

_STORE = _os.environ.get("BMLL2_STUB_STORE", _os.path.join(_os.getcwd(), "_stub_bmll_storage"))


def _p(path):
    return _os.path.join(_STORE, str(path).lstrip("/"))


def create_folder(path, area="user", ensure_exists=False):
    _os.makedirs(_p(path), exist_ok=True)


def put_file(local, remote_dir, remote_filename=None, area="user"):
    _os.makedirs(_p(remote_dir), exist_ok=True)
    _shutil.copy(local, _os.path.join(_p(remote_dir), remote_filename or _os.path.basename(local)))


def list_files(area="user", path="/"):
    d = _p(path)
    return [f"{path.rstrip('/')}/{n}" for n in sorted(_os.listdir(d))] if _os.path.isdir(d) else []


def get_file(filename, area="user", local_dir=".", local_filename=None):
    _shutil.copy(_p(filename), _os.path.join(local_dir, local_filename or _os.path.basename(filename)))
