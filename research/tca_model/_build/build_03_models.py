"""Build research/tca_model/03_model_zoo.ipynb (runs locally, in SIMP's backend environment).
    python3 build_03_models.py ../03_model_zoo.ipynb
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
# SIMP TCA: the model zoo (notebook 03)

Every cost model trained and scored the same way on `tca_dataset.parquet`, each saved to `models/` for SIMP:

    cd backend
    uv run --with jupyterlab jupyter lab ../research/tca_model/03_model_zoo.ipynb
    uv run simp data register-tca-models ../research/tca_model/models

It runs in SIMP's own environment (scikit-learn is a SIMP dependency) and builds its inputs with
`simp.data.stc_features.design_matrix`, the function SIMP uses to predict, so training and the app cannot drift.

Target: **`crossing_bps`**, the expected cost of working an order from its start to the close against the arrival
mid (the expected implementation shortfall: the drift has mean zero). Tests: the **last quarter of the days**,
on names seen in training and on **names never seen**.

| Model | Kind |
|---|---|
| `simp_t1` | SIMP's T1 cost today: ½ spread + 0.7 σ_d √(Q/ADV20) (no fitting) |
| `sqrt_law` | the square-root law fitted: c + a·spread/2 + Y·σ_stc·√(Q/ADV30) |
| `spread_participation` | linear in spread × participation (√p, p, p²) |
| `loglinear` | ridge regression on the log cost (a power law) |
| `splines` | additive splines on the log cost (a GAM: one smooth curve per input) |
| `random_forest` | random forest |
| `hgb_squared`, `hgb_poisson`, `hgb_gamma` | gradient boosting, cost forced to rise with size, participation, spread, child/depth |
| `hgb_q10`, `hgb_q50`, `hgb_q90` | the same at the 10/50/90th percentile: the range around the estimate |
| `lightgbm`, `xgboost` | if installed (macOS needs `brew install libomp`) |
| `mlp` | neural net on the log cost |
| `ensemble` | the mean of the boosting models (still rises with size) |
| `*_daily` | gradient boosting, LightGBM, XGBoost and their mean on **daily inputs only**: they price orders on any date (from 2022), where the others need the 30-minute history (from 2026-03-16) |
''')

code(r'''
DATA = "tca_dataset.parquet"
OUT = "models"
TEST_SHARE = 0.25        # last share of the dates: out-of-time test
NAME_TEST_SHARE = 0.20   # share of names held out entirely
TRAIN_ROWS = 2_000_000   # sampled for the fits (orders of one ticker-day are near-copies)
SMALL_TRAIN_ROWS = 500_000  # for the slower models (random forest, neural net, splines)
EVAL_ROWS = 1_000_000
MAX_BEYOND = 0.01
SEED = 7

import time, warnings
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import polars as pl
from sklearn.ensemble import HistGradientBoostingRegressor, RandomForestRegressor
from sklearn.linear_model import Ridge
from sklearn.neural_network import MLPRegressor
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import SplineTransformer, StandardScaler

from simp.analytics.tca_models import TcaModel
from simp.data.stc_features import DAILY_FEATURES, FORMULA_INPUTS, MODEL_FEATURES, design_matrix

warnings.filterwarnings("ignore", category=RuntimeWarning)
pd.set_option("display.width", 220)
pd.set_option("display.max_columns", 40)
rng = np.random.default_rng(SEED)
T0 = time.time()
Path(OUT).mkdir(exist_ok=True)

NEED = ["permno", "date", "pct_adv30_plan", "crossing_bps", "is_bps", "has_stc_history", "beyond_depth_frac",
        "wide_quotes", "arrival_spread_bps", "realised_spread_bps", "qty", "adv30", "adv20_lit", "hist_stc_volume",
        "hist_stc_spread_bps", "hist_stc_depth_shares", "hist_stc_cancel_ratio", "hist_stc_vol_bps",
        "hist_stc_vol_pk_bps", "hist_stc_volume_frac", "price_lag1", "mcap_lag1", "mic", "side", "start_bucket",
        "spread_bps_lag1", "sweep_100k_bps_lag1", "vol_intraday_lag1_bps", "sigma_cc_20d_bps", "close_auction_share30"]
have = set(pl.read_parquet_schema(DATA))
raw = pl.read_parquet(DATA, columns=[c for c in NEED if c in have])
n0 = raw.height
if "wide_quotes" not in raw.columns:  # a table built before the flag: the rule in stc_features.dataset
    hs = pl.col("hist_stc_spread_bps")
    raw = raw.with_columns(((pl.col("arrival_spread_bps") > pl.max_horizontal(10 * hs, pl.lit(100.0)))
                            | (pl.col("realised_spread_bps") > pl.max_horizontal(5 * hs, pl.lit(50.0)))).alias("wide_quotes"))
raw = raw.filter(pl.col("has_stc_history") & (pl.col("beyond_depth_frac").fill_null(0) <= MAX_BEYOND)
                 & ~pl.col("wide_quotes") & (pl.col("crossing_bps") > 0))
X_all = design_matrix(raw)
D = pl.concat([raw.select("permno", "date", "pct_adv30_plan", "crossing_bps", "is_bps"), X_all], how="horizontal")
F = list(MODEL_FEATURES)
missing = {c: round(v, 4) for c, v in zip(F, D.select([pl.col(c).is_null().mean() for c in F]).row(0)) if v > 0}
print(f"{D.height:,} of {n0:,} orders kept; {D['permno'].n_unique()} names, {D['date'].n_unique()} days; "
      f"{len(F)} features; missing: {missing or 'none'} ({time.time() - T0:.0f}s)")
''')

md("## Splits: later days, and names never seen")
code(r'''
days = np.sort(D["date"].unique().to_numpy())
cut = pd.Timestamp(days[int(len(days) * (1 - TEST_SHARE))]).date()
names = D["permno"].unique().to_numpy()
held = rng.choice(names, size=int(len(names) * NAME_TEST_SHARE), replace=False)
is_held = pl.col("permno").is_in(held.tolist())


def sample(df, n):
    return (df.sample(n=n, seed=SEED) if df.height > n else df).to_pandas()


train_pl = D.filter((pl.col("date") < cut) & ~is_held)
tr = sample(train_pl, TRAIN_ROWS)
tr_small = tr.sample(n=min(SMALL_TRAIN_ROWS, len(tr)), random_state=SEED)
ev = {"later days": sample(D.filter((pl.col("date") >= cut) & ~is_held), EVAL_ROWS),
      "unseen names": sample(D.filter((pl.col("date") >= cut) & is_held), EVAL_ROWS)}
FILL = tr[F].median().to_dict()
print(f"train {len(tr):,} of {train_pl.height:,} rows ({train_pl['date'].n_unique()} days, "
      f"{train_pl['permno'].n_unique()} names) | test from {pd.Timestamp(cut):%Y-%m-%d}: "
      + ", ".join(f"{k} {len(v):,}" for k, v in ev.items()))
''')

md("## Scoring: accuracy, bias, and whether the cost rises with size")
code(r'''
SIZES = np.array([0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0]) / 100
# the same 5,000 test orders at each size (0.05% -> 10% of ADV30): does a model's cost ever fall as size grows?
mono_raw = raw.filter((pl.col("date") >= cut) & ~is_held).sample(n=5_000, seed=SEED)
SIZE_X = [design_matrix(mono_raw.with_columns((pl.col("adv30") * s_).alias("qty"))).to_pandas() for s_ in SIZES]


def scores(model):
    out = {}
    for k, df in ev.items():
        t = time.time()
        p = model.predict(df)
        dt = (time.time() - t) / len(df) * 1e6
        y = df["crossing_bps"].to_numpy()
        ok = np.isfinite(p)
        r2 = 1 - ((y[ok] - p[ok]) ** 2).sum() / ((y[ok] - y[ok].mean()) ** 2).sum()
        out[k] = {"R2": round(float(r2), 4), "MAE": round(float(np.abs(y[ok] - p[ok]).mean()), 3),
                  "bias": round(float(p[ok].mean() - y[ok].mean()), 3), "coverage": round(float(ok.mean()), 4)}
    c = np.column_stack([model.predict(x) for x in SIZE_X])
    out["falls_with_size"] = round(float((np.diff(c, axis=1) < -0.01).any(axis=1).mean()), 4)
    out["us_per_order"] = round(dt, 2)
    return out


ZOO, BOARD = {}, []


def add(model, fit_s, role="estimate"):
    t = time.time()
    s = scores(model)
    model.meta.update({"scores": s, "role": role, "fit_seconds": round(fit_s, 1),
                       "trained_on": {"from": str(pd.Timestamp(train_pl['date'].min()).date()),
                                      "to": str(pd.Timestamp(train_pl['date'].max()).date()),
                                      "rows": len(tr), "names": int(train_pl['permno'].n_unique())},
                       "monotone_in_size": s["falls_with_size"] == 0})
    ZOO[model.name] = model
    joblib.dump(model, f"{OUT}/{model.name}.joblib", compress=3)
    row = {"model": model.name, "role": role, "fit_s": round(fit_s, 1), "us/order": s["us_per_order"],
           "falls_with_size": s["falls_with_size"]}
    for k in ev:
        row.update({f"R2 {k}": s[k]["R2"], f"MAE {k}": s[k]["MAE"], f"bias {k}": s[k]["bias"]})
    BOARD.append(row)
    print(f"{model.name:22s} R2 {s['later days']['R2']:.3f} / {s['unseen names']['R2']:.3f}  MAE "
          f"{s['later days']['MAE']:.2f}  bias {s['later days']['bias']:+.2f}  falls with size "
          f"{s['falls_with_size']:.1%}  (fit {fit_s:.0f}s)")
    return model


y_tr = tr["crossing_bps"].to_numpy()
ylog_tr = np.log(y_tr)
''')

md("## 1. Formulas: SIMP's T1 today, the square-root law, spread × participation")
code(r'''
add(TcaModel("simp_t1", "formula", ["spread_bps_lag1", "vol_intraday_lag1_bps", "qty", "adv20_lit"],
             formula="simp_t1", meta={"description": "SIMP's T1 cost today: 1/2 spread + 0.7 sigma_d sqrt(Q/ADV20)"}), 0)


def ols(cols):
    A = np.column_stack([np.ones(len(tr))] + cols)
    ok = np.isfinite(A).all(axis=1)
    return np.linalg.lstsq(A[ok], y_tr[ok], rcond=None)[0].tolist()


t = time.time()
P, hs, v = tr["participation_stc"].to_numpy(), tr["half_spread"].to_numpy(), tr["hist_stc_vol_bps"].to_numpy()
add(TcaModel("sqrt_law", "formula", ["half_spread", "hist_stc_vol_bps", "pct_adv30"], formula="sqrt_law",
             coef=ols([hs, v * np.sqrt(tr["pct_adv30"].to_numpy())]),
             meta={"description": "square-root law fitted: c + a spread/2 + Y sigma_stc sqrt(Q/ADV30)"}), time.time() - t)
t = time.time()
add(TcaModel("spread_participation", "formula", ["half_spread", "participation_stc", "hist_stc_vol_bps"],
             formula="spread_participation", coef=ols([hs, hs * np.sqrt(P), hs * P, hs * P ** 2, v * np.sqrt(P)]),
             meta={"description": "linear: spread x participation (sqrt p, p, p^2) + sigma_stc sqrt p"}), time.time() - t)
''')

md("## 2. Linear and additive models on the log cost")
code(r'''
def smear(model):  # mean of exp(residual) on the training sample: back from the log scale to the mean
    p = np.log(np.maximum(model.predict(tr_small), 1e-9))
    return float(np.mean(np.exp(np.log(tr_small["crossing_bps"].to_numpy()) - p)))


t = time.time()
sc = StandardScaler().fit(tr[F].fillna(FILL).to_numpy())
lin = Ridge(alpha=1.0).fit(sc.transform(tr[F].fillna(FILL).to_numpy()), ylog_tr)
m = TcaModel("loglinear", "sklearn", F, estimator=lin, scaler=sc, target="log", fill=FILL,
             meta={"description": "ridge regression on log cost (a power law in every input)"})
m.smear = smear(m)
add(m, time.time() - t)

SPL = ["log_participation", "log_pct_adv30", "hist_stc_spread_bps", "log_child_over_depth", "start_bucket",
       "log_adv30_usd", "sweep_100k_bps_lag1", "hist_stc_volume_frac", "log_depth_usd", "hist_stc_cancel_ratio"]
SPL = [c for c in SPL if c in F]
t = time.time()
gam = make_pipeline(SplineTransformer(n_knots=7, degree=3, extrapolation="linear"), Ridge(alpha=1.0))
gam.fit(tr_small[SPL].fillna(FILL), np.log(tr_small["crossing_bps"].to_numpy()))
m = TcaModel("splines", "sklearn", SPL, estimator=gam, target="log", fill={c: FILL[c] for c in SPL},
             meta={"description": "additive cubic splines on log cost (a GAM): one smooth curve per input"})
m.smear = smear(m)
add(m, time.time() - t)
''')

md("## 3. Random forest")
code(r'''
t = time.time()
rf = RandomForestRegressor(n_estimators=60, max_depth=14, min_samples_leaf=50, max_features=0.5, n_jobs=-1,
                           random_state=SEED).fit(tr_small[F].fillna(FILL), tr_small["crossing_bps"])
add(TcaModel("random_forest", "sklearn", F, estimator=rf, fill=FILL,
             meta={"description": "random forest, 60 trees of depth 14"}), time.time() - t)
''')

md("## 4. Gradient boosting (monotone in size, participation, spread and child/depth)")
code(r'''
MONO = [MODEL_FEATURES[f] for f in F]


def hgb(loss, mono=None, **kw):
    return HistGradientBoostingRegressor(loss=loss, learning_rate=0.08, max_iter=600, max_leaf_nodes=63,
                                         min_samples_leaf=200, l2_regularization=1.0, monotonic_cst=mono or MONO,
                                         early_stopping=True, validation_fraction=0.1, n_iter_no_change=25,
                                         random_state=SEED, **kw)


for loss in ("squared_error", "poisson", "gamma"):
    t = time.time()
    est = hgb(loss).fit(tr[F], y_tr)
    name = {"squared_error": "hgb_squared", "poisson": "hgb_poisson", "gamma": "hgb_gamma"}[loss]
    add(TcaModel(name, "sklearn", F, estimator=est,
                 meta={"description": f"gradient boosting, {loss} loss, {est.n_iter_} trees, monotone"}), time.time() - t)

for q in (0.1, 0.5, 0.9):
    t = time.time()
    est = hgb("quantile", quantile=q).fit(tr[F], y_tr)
    add(TcaModel(f"hgb_q{int(q * 100)}", "sklearn", F, estimator=est,
                 meta={"description": f"gradient boosting, {int(q * 100)}th percentile of the cost", "quantile": q}),
        time.time() - t, role="range")
''')

md("## 5. LightGBM and XGBoost (only if installed: on macOS they need `brew install libomp`)")
code(r'''
try:
    import lightgbm as lgb

    t = time.time()
    est = lgb.LGBMRegressor(objective="gamma", n_estimators=800, learning_rate=0.05, num_leaves=63,
                            min_child_samples=200, monotone_constraints=MONO, subsample=0.8, subsample_freq=1,
                            colsample_bytree=0.8, random_state=SEED, verbose=-1).fit(tr[F], y_tr)
    add(TcaModel("lightgbm", "sklearn", F, estimator=est, meta={"description": "LightGBM, gamma, monotone"}), time.time() - t)
except Exception as e:  # noqa: BLE001
    print("lightgbm skipped:", type(e).__name__, str(e)[:120])
try:
    import xgboost as xgb

    t = time.time()
    est = xgb.XGBRegressor(objective="reg:gamma", n_estimators=800, learning_rate=0.05, max_depth=8,
                           min_child_weight=50, subsample=0.8, colsample_bytree=0.8, tree_method="hist",
                           monotone_constraints="(" + ",".join(map(str, MONO)) + ")", random_state=SEED).fit(tr[F], y_tr)
    add(TcaModel("xgboost", "sklearn", F, estimator=est, meta={"description": "XGBoost, gamma, monotone"}), time.time() - t)
except Exception as e:  # noqa: BLE001
    print("xgboost skipped:", type(e).__name__, str(e)[:120])
''')

md("## 6. Neural net (MLP on the log cost)")
code(r'''
t = time.time()
nn_sc = StandardScaler().fit(tr_small[F].fillna(FILL).to_numpy())
nn = MLPRegressor(hidden_layer_sizes=(64, 64, 32), alpha=1e-4, batch_size=2048, learning_rate_init=1e-3,
                  max_iter=80, early_stopping=True, n_iter_no_change=6, random_state=SEED)
nn.fit(nn_sc.transform(tr_small[F].fillna(FILL).to_numpy()), np.log(tr_small["crossing_bps"].to_numpy()))
m = TcaModel("mlp", "sklearn", F, estimator=nn, scaler=nn_sc, target="log", fill=FILL,
             meta={"description": f"neural net 64-64-32 on log cost, {nn.n_iter_} epochs"})
m.smear = smear(m)
add(m, time.time() - t)
''')

md(r'''
## 7. Models on daily inputs only: they price orders on any date (from 2022)

The models above read the 30-minute start-to-close history, which exists from 2026-03-16 only, so SIMP runs
before then get no estimate from them. These use only daily inputs (ADV30, the previous day's spread, sweep cost
and intraday volatility, 20-day volatility, price, market cap, the closing auction's share) and the start time.
They are trained on the same orders and scored on the same test, so the cost of leaving out the history shows
directly. Applied to 2022, they assume costs relate to these inputs as they did in 2026.
''')
code(r'''
FD = list(DAILY_FEATURES)
MONO_D = [DAILY_FEATURES[f] for f in FD]
t = time.time()
est = hgb("gamma", mono=MONO_D).fit(tr[FD], y_tr)
add(TcaModel("hgb_gamma_daily", "sklearn", FD, estimator=est,
             meta={"description": f"gradient boosting, gamma, daily inputs only (any date), {est.n_iter_} trees, monotone",
                   "inputs": "daily"}), time.time() - t)
try:
    import lightgbm as lgb

    t = time.time()
    est = lgb.LGBMRegressor(objective="gamma", n_estimators=800, learning_rate=0.05, num_leaves=63,
                            min_child_samples=200, monotone_constraints=MONO_D, subsample=0.8, subsample_freq=1,
                            colsample_bytree=0.8, random_state=SEED, verbose=-1).fit(tr[FD], y_tr)
    add(TcaModel("lightgbm_daily", "sklearn", FD, estimator=est,
                 meta={"description": "LightGBM, gamma, daily inputs only (any date), monotone", "inputs": "daily"}),
        time.time() - t)
except Exception as e:  # noqa: BLE001
    print("lightgbm_daily skipped:", type(e).__name__, str(e)[:120])
try:
    import xgboost as xgb

    t = time.time()
    est = xgb.XGBRegressor(objective="reg:gamma", n_estimators=800, learning_rate=0.05, max_depth=8,
                           min_child_weight=50, subsample=0.8, colsample_bytree=0.8, tree_method="hist",
                           monotone_constraints="(" + ",".join(map(str, MONO_D)) + ")", random_state=SEED).fit(tr[FD], y_tr)
    add(TcaModel("xgboost_daily", "sklearn", FD, estimator=est,
                 meta={"description": "XGBoost, gamma, daily inputs only (any date), monotone", "inputs": "daily"}),
        time.time() - t)
except Exception as e:  # noqa: BLE001
    print("xgboost_daily skipped:", type(e).__name__, str(e)[:120])
members_d = [ZOO[k] for k in ("hgb_gamma_daily", "lightgbm_daily", "xgboost_daily") if k in ZOO]
add(TcaModel("ensemble_daily", "ensemble", FD, members=members_d,
             meta={"description": "mean of " + ", ".join(m_.name for m_ in members_d) + " (any date)", "inputs": "daily"}), 0)
''')

md("## 8. Ensemble: the mean of the boosting models (an average of models that rise with size still does)")
code(r'''
members = [ZOO[k] for k in ("hgb_gamma", "hgb_poisson", "hgb_squared", "lightgbm", "xgboost") if k in ZOO]  # history-based
add(TcaModel("ensemble", "ensemble", F, members=members,
             meta={"description": "mean of " + ", ".join(m_.name for m_ in members)}), 0)
''')

md("## 9. Scoreboard (test: the last quarter of the days)")
code(r'''
board = pd.DataFrame(BOARD).set_index("model")
board.to_csv(f"{OUT}/scoreboard.csv")
est = board[board["role"] == "estimate"].sort_values("MAE later days")
print(est.drop(columns="role").to_string())
print()
print("ranges:", board[board["role"] == "range"].index.tolist())
for split, df in ev.items():
    y = df["crossing_bps"].to_numpy()
    cov = {k: round(float((y <= ZOO[k].predict(df)).mean()), 3) for k in ("hgb_q10", "hgb_q50", "hgb_q90")}
    print(f"{split}: share of actual costs below each percentile model (ideal 0.1 / 0.5 / 0.9): {cov}")
monotone = est[est["falls_with_size"] == 0]
BEST = monotone.index[0] if len(monotone) else est.index[0]
print(f"\nbest model that rises with size: {BEST}")
''')

md("## 10. Calibration of the best model and what it uses")
code(r'''
from sklearn.inspection import permutation_importance

df = ev["later days"]
p = ZOO[BEST].predict(df)
for by in ("pct_adv30_plan", "start_bucket"):
    print(df.assign(pred=p).groupby(by).agg(actual=("crossing_bps", "mean"), predicted=("pred", "mean")).round(2).T.to_string(), "\n")
if ZOO[BEST].kind == "sklearn" and ZOO[BEST].scaler is None:
    s = df.sample(n=min(100_000, len(df)), random_state=SEED)
    pi = permutation_importance(ZOO[BEST].estimator, s[F], s["crossing_bps"], n_repeats=3, random_state=SEED, n_jobs=1)
    imp = pd.Series(pi.importances_mean, index=F).sort_values(ascending=False)
    print((imp / imp.clip(lower=0).sum()).round(3).to_string())
print(f"\nsaved {len(ZOO)} models to {OUT}/ (total {time.time() - T0:.0f}s); next, in backend:")
print("    uv run simp data register-tca-models ../research/tca_model/models")
''')

nb = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                                   "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}
Path(sys.argv[1]).write_text(json.dumps(nb, indent=1))
print("wrote", sys.argv[1], len(cells), "cells")
