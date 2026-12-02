"""Build research/tca_model/02_baseline_regression.ipynb (runs locally on tca_dataset.parquet).
    python3 build_02_regression.py ../02_baseline_regression.ipynb
"""

import json
import sys
from pathlib import Path

cells = []


def md(s):
    cells.append({"cell_type": "markdown", "metadata": {}, "source": s.strip("\n")})


def code(s):
    cells.append({"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": s.strip("\n")})


md(r'''
# SIMP TCA: baseline regression (notebook 02)

Runs **locally**, on the table SIMP builds from the Lab's target:

    cd backend
    uv run simp data tca-dataset --targets ~/Downloads/simp_tca_target.zip --out ../research/tca_model/tca_dataset.parquet
    uv run --with jupyterlab jupyter lab ../research/tca_model/02_baseline_regression.ipynb

One row per simulated parent order (TWAP from a start time to 15:59, replayed on the real L3 book). Target:
**`is_bps`**, slippage against the arrival mid in bps (positive = cost) = `crossing_bps` (child prices against the
mid at the time: spread and depth) + `drift_bps` (the mid's move from arrival: timing). Features, all known before
the order starts: `hist_stc_vol_bps`, `hist_stc_spread_bps`, `pct_adv30` (= quantity / ADV30), and more
(docs/tca-regression.md).

Models here are the classical baseline every later model (gradient boosting, neural nets) has to beat:

1. **Square-root law** on `is_bps`: `is_bps = c + a · spread/2 + Y · σ_stc · √(Q/ADV30)`
2. The same on **`crossing_bps`**: the expected cost without the timing noise (in a replay the drift does not
   depend on our order, so both have the same expectation; `crossing_bps` is far less noisy)
3. **Scale-free**: `is_bps / σ_stc = c + a · (spread/σ_stc)/2 + Y · √(Q/ADV30)`
4. **Risk:** the standard deviation of the drift against `σ_stc / √3` (a TWAP's average price drifts like a
   Brownian motion averaged over the window)

Split: the last quarter of the dates is held out (out of time).
''')

code(r'''
DATA = "tca_dataset.parquet"
TEST_SHARE = 0.25   # last share of dates held out
MAX_BEYOND = 0.01   # drop orders that ran past the visible book by more than this share (priced at the last level)

import numpy as np
import pandas as pd

pd.set_option("display.width", 160)
import pyarrow.parquet as pq

COLS = ["permno", "date", "start_bucket", "side", "pct_adv30_plan", "pct_adv30", "adv30", "adv30_plan", "is_bps",
        "crossing_bps", "drift_bps", "hist_stc_vol_bps", "hist_stc_spread_bps", "participation_stc",
        "spread_over_vol", "is_over_vol", "has_stc_history", "beyond_depth_frac", "book_agree_share", "venue_share",
        "wide_quotes", "arrival_spread_bps", "realised_spread_bps"]
have = set(pq.ParquetFile(DATA).schema_arrow.names)
D = pd.read_parquet(DATA, columns=[c for c in COLS if c in have])  # millions of rows: only what is used
n0 = len(D)
# data checks first (docs/tca-regression.md, "Checks"): a bad target shows here before any fit
chk = {
    "ticker-days": D.groupby(["permno", "date"]).ngroups, "names": D["permno"].nunique(), "days": D["date"].nunique(),
    "has_stc_history": round(float(D["has_stc_history"].mean()), 3),
    "book_agree_share (min)": round(float(D["book_agree_share"].min()), 3) if "book_agree_share" in D else None,
    "venue_share (median)": round(float(D["venue_share"].median()), 3) if "venue_share" in D else "missing: target v1",
    "adv30 plan / features (max |diff|)": round(float((D["adv30_plan"] / D["adv30"] - 1).abs().max()), 6)
    if "adv30_plan" in D else None,
}
print(chk)
print("share of orders past the visible book (> MAX_BEYOND), by size:",
      D.assign(b=D["beyond_depth_frac"].fillna(0) > MAX_BEYOND).groupby("pct_adv30_plan")["b"].mean().round(3).to_dict())
D = D[D["has_stc_history"] & (D["adv30"] > 0) & D["is_bps"].notna() & D["hist_stc_spread_bps"].notna()]
D = D[D["beyond_depth_frac"].fillna(0) <= MAX_BEYOND]
if "wide_quotes" not in D:  # a table built before the flag: the same rule as simp.data.stc_features.dataset
    hs = D["hist_stc_spread_bps"]
    D["wide_quotes"] = ((D["arrival_spread_bps"] > np.maximum(10 * hs, 100)) | (D["realised_spread_bps"] > np.maximum(5 * hs, 50)))
print(f"dropped {int(D['wide_quotes'].sum()):,} orders on books with only far-off placeholder quotes")
D = D[~D["wide_quotes"]].copy()
D["date"] = pd.to_datetime(D["date"])
D["sqrt_pct_adv30"] = np.sqrt(D["pct_adv30"])
D["half_spread"] = D["hist_stc_spread_bps"] / 2
D["impact_x"] = D["hist_stc_vol_bps"] * D["sqrt_pct_adv30"]
print(f"{len(D):,} of {n0:,} parent orders kept; {D['permno'].nunique()} names, {D['date'].nunique()} days, "
      f"{D['date'].min():%Y-%m-%d} to {D['date'].max():%Y-%m-%d}")
''')

md("## What the target looks like")
code(r'''
by = D.groupby("pct_adv30_plan").agg(
    n=("is_bps", "size"), is_bps=("is_bps", "mean"), crossing_bps=("crossing_bps", "mean"),
    drift_mean=("drift_bps", "mean"), drift_sd=("drift_bps", "std"), half_spread=("half_spread", "mean"),
    participation=("participation_stc", "median"))
print(by.round(3).to_string())
print()
bs = D.groupby("start_bucket").agg(
    n=("is_bps", "size"), crossing_bps=("crossing_bps", "mean"), drift_sd=("drift_bps", "std"),
    hist_stc_vol=("hist_stc_vol_bps", "mean"), hist_stc_spread=("hist_stc_spread_bps", "mean"))
print(bs.round(3).to_string())
''')

md("## Out-of-time split and an OLS helper")
code(r'''
days = np.sort(D["date"].unique())
cut = days[int(len(days) * (1 - TEST_SHARE))] if len(days) > 3 else days[-1]
train, test = D[D["date"] < cut], D[D["date"] >= cut]
print(f"train {len(train):,} rows ({train['date'].nunique()} days) | test {len(test):,} rows from {pd.Timestamp(cut):%Y-%m-%d}")


def ols(df, y, xs):
    X = np.column_stack([np.ones(len(df))] + [df[c].to_numpy(float) for c in xs])
    Y = df[y].to_numpy(float)
    beta, *_ = np.linalg.lstsq(X, Y, rcond=None)
    resid = Y - X @ beta
    # standard errors clustered by day (orders on the same day share the market's move)
    g = df["date"].to_numpy()
    XtX_inv = np.linalg.pinv(X.T @ X)
    meat = np.zeros((X.shape[1], X.shape[1]))
    for d in np.unique(g):
        m = g == d
        s = X[m].T @ resid[m]
        meat += np.outer(s, s)
    se = np.sqrt(np.diag(XtX_inv @ meat @ XtX_inv))
    return pd.DataFrame({"coef": beta, "se_by_day": se}, index=["const"] + list(xs)), beta


def score(df, y, xs, beta):
    X = np.column_stack([np.ones(len(df))] + [df[c].to_numpy(float) for c in xs])
    p, Y = X @ beta, df[y].to_numpy(float)
    ss = ((Y - Y.mean()) ** 2).sum()
    return {"R2": float(1 - ((Y - p) ** 2).sum() / ss) if ss > 0 else float("nan"), "MAE": float(np.abs(Y - p).mean()),
            "mean_actual": float(Y.mean()), "mean_pred": float(p.mean())}, p
''')

md("## 1–2. Square-root law, on `is_bps` and on `crossing_bps`")
code(r'''
XS = ["half_spread", "impact_x"]
results = {}
for y in ("is_bps", "crossing_bps"):
    coefs, beta = ols(train, y, XS)
    tr, _ = score(train, y, XS, beta)
    te, pred = score(test, y, XS, beta)
    results[y] = (beta, pred)
    print(f"--- {y} = c + a * half_spread + Y * sigma_stc * sqrt(Q/ADV30)")
    print(coefs.round(4).to_string())
    print("train", {k: round(v, 4) for k, v in tr.items()})
    print("test ", {k: round(v, 4) for k, v in te.items()})
    print()
''')

md("## 3. Scale-free: cost in units of start-to-close volatility")
code(r'''
D["half_spread_over_vol"] = D["spread_over_vol"] / 2
train, test = D[D["date"] < cut], D[D["date"] >= cut]
XS3 = ["half_spread_over_vol", "sqrt_pct_adv30"]
coefs, beta3 = ols(train, "is_over_vol", XS3)
print(coefs.round(4).to_string())
print("test ", {k: round(v, 4) for k, v in score(test, "is_over_vol", XS3, beta3)[0].items()})
''')

md("## Test set: predicted against actual by order size (model 2, the expected cost)")
code(r'''
beta2, pred2 = results["crossing_bps"]
T = test.assign(pred=pred2)
tab = T.groupby("pct_adv30_plan").agg(n=("pred", "size"), actual_crossing=("crossing_bps", "mean"),
                                      predicted=("pred", "mean"), actual_is=("is_bps", "mean"))
print(tab.round(3).to_string())
''')

md("## 4. Risk: does `hist_stc_vol_bps` predict how much the drift varies?")
code(r'''
D["vol_bin"] = pd.qcut(D["hist_stc_vol_bps"], 10, duplicates="drop")
risk = D.groupby("vol_bin", observed=True).agg(
    n=("drift_bps", "size"), drift_sd=("drift_bps", "std"), predicted_sd=("hist_stc_vol_bps", lambda s: s.mean() / np.sqrt(3)))
risk["ratio"] = risk["drift_sd"] / risk["predicted_sd"]
print(risk.round(3).to_string())
print("ratio near 1: the historic start-to-close volatility is a calibrated risk forecast for a TWAP to the close")
''')

md(r'''
## 5. What drives the cost here: spread and participation, not volatility

The replay prices each child on the real visible book (no price impact), so its cost is the spread plus walking
the book, which grows with the share of the volume the order takes while it works (`participation_stc`, which
also captures the start time: a later start has less volume left). On the full table (Nov 2026) this form had
test R² 0.32 against 0.03 for the square-root law, and the volatility term added nothing.
''')
code(r'''
P = D["participation_stc"]
for c, v in {"hs_sqrtp": D["half_spread"] * np.sqrt(P), "hs_p": D["half_spread"] * P, "hs_p2": D["half_spread"] * P ** 2,
             "vol_sqrtp": D["hist_stc_vol_bps"] * np.sqrt(P)}.items():
    D[c] = v
train, test = D[D["date"] < cut], D[D["date"] >= cut]
XS5 = ["half_spread", "hs_sqrtp", "hs_p", "hs_p2", "vol_sqrtp"]
coefs, beta5 = ols(train, "crossing_bps", XS5)
print(coefs.round(4).to_string())
te5, pred5 = score(test, "crossing_bps", XS5, beta5)
print("test ", {k: round(v, 4) for k, v in te5.items()})
T5 = test.assign(pred=pred5)
for by in ("pct_adv30_plan", "start_bucket"):
    print(T5.groupby(by).agg(actual=("crossing_bps", "mean"), predicted=("pred", "mean")).round(2).T.to_string())
''')

md(r'''
## Next steps

- **Gradient boosting** on the same split (`uv run --with scikit-learn ...`): `HistGradientBoostingRegressor` with
  monotone constraints (+1 on `pct_adv30`, `hist_stc_vol_bps`, `hist_stc_spread_bps`), quantile loss for the cost
  distribution; add `participation_stc`, `sigma_cc_20d_bps`, `spread_bps_lag1`, `sweep_100k_bps_lag1`, `start_bucket`,
  price and market cap.
- **Neural net**: an MLP on the scale-free inputs, with a mean head (cost) and a variance head (risk).
- **Validation**: also hold out names (group by `permno`), not only dates.
- **Real fills** replace `is_bps` with real slippage; the features and this notebook stay the same.
''')

nb = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                                   "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}
Path(sys.argv[1]).write_text(json.dumps(nb, indent=1))
print("wrote", sys.argv[1], len(cells), "cells")
