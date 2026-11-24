"""stub bmll (reference + time_series) for the definition check"""
import pandas as _pd, numpy as _np
class _R:
    @staticmethod
    def query(start_date=None, end_date=None, object_type=None, MIC=None, Ticker=None, **k):
        return _pd.DataFrame({"ListingId": [1, 2], "Ticker": ["AAPL", "KO"], "IsPrimary": [True, True]})
class _T:
    @staticmethod
    def query(start_date, end_date, metric, frequency="D", object_ids=None, object_type="Listing", **k):
        days = _pd.bdate_range(start_date, end_date)
        rows = []
        for i in object_ids:
            for d in days:
                r = {"ListingId": i, "Date": d}
                for s in ("Bid", "Ask"):
                    for lv in range(1, 6):
                        r[f"FillProbability|{s}{lv}"] = 0.3 / lv
                rows.append(r)
        return _pd.DataFrame(rows)
reference, time_series = _R(), _T()
