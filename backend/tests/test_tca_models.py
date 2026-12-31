"""Pre-trade cost models (simp.analytics.tca_models; docs/tca-regression.md): SIMP's T1 formula as a model,
the registry in the lake, the shared design matrix, and the comparison with realised costs."""

from __future__ import annotations

import math
from datetime import date

import joblib
import numpy as np
import pandas as pd
import polars as pl
import pytest
from sklearn.linear_model import LinearRegression

from simp.analytics import tca_models as tm
from simp.config.run_config import CostModelParams
from simp.data.stc_features import DAILY_FEATURES, FORMULA_INPUTS, MODEL_FEATURES, design_matrix
from simp.errors import DataMissingError
from simp.execution.impact import arrival_is_bps


def test_simp_t1_model_is_simps_own_formula() -> None:
    X = pd.DataFrame(
        {
            "spread_bps_lag1": [4.0, 12.0, 30.0],
            "vol_intraday_lag1_bps": [150.0, 220.0, 0.0],
            "qty": [1_000.0, 50_000.0, 10.0],
            "adv20_lit": [1e6, 2e6, 1e5],
        }
    )
    got = tm.FORMULAS["simp_t1"](X, None)
    want = [
        arrival_is_bps(q, a, s / 1e4, sp, CostModelParams())
        for q, a, s, sp in X[["qty", "adv20_lit", "vol_intraday_lag1_bps", "spread_bps_lag1"]].to_numpy()
    ]
    assert got == pytest.approx(want)


def _frame(n: int = 4) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "qty": [1_000.0, 10_000.0, 100_000.0, 500.0][:n],
            "adv30": [1e6] * n,
            "adv20_lit": [6e5] * n,
            "hist_stc_volume": [5e5, 5e5, 2e5, 9e5][:n],
            "hist_stc_spread_bps": [5.0, 5.0, 8.0, 3.0][:n],
            "hist_stc_depth_shares": [800.0, 800.0, 400.0, None][:n],
            "price_lag1": [50.0] * n,
            "mcap_lag1": [1e7] * n,
            "mic": ["XNYS", "XNAS", "XNYS", "XNAS"][:n],
            "side": ["BUY", "SELL", "BUY", "SELL"][:n],
            "start_bucket": [0, 4, 12, 1][:n],
            "hist_stc_vol_bps": [150.0, 100.0, 40.0, 140.0][:n],
        }
    )


def test_design_matrix_columns_and_definitions() -> None:
    X = design_matrix(_frame())
    assert X.columns == list(dict.fromkeys([*MODEL_FEATURES, *DAILY_FEATURES, *FORMULA_INPUTS]))
    r = X.row(2, named=True)
    assert r["log_pct_adv30"] == pytest.approx(math.log(0.1))
    assert r["log_participation"] == pytest.approx(math.log(100_000 / 2e5))
    assert r["log_child_over_depth"] == pytest.approx(math.log(100_000 / (389 - 360) / 400))
    assert r["spread_ticks"] == pytest.approx(8.0 * 50 / 100) and r["is_nyse"] == 1.0 and r["is_buy"] == 1.0
    assert X.row(0, named=True)["log_child_over_depth"] == pytest.approx(math.log(1_000 / 388 / 800))  # 09:31
    assert X["log_child_over_depth"][3] is None  # no depth: left for the model to fill
    assert X["sweep_100k_bps_lag1"].is_null().all()  # absent inputs become nulls, not errors


def _sk_model() -> tm.TcaModel:
    X = design_matrix(_frame()).to_pandas()
    feats = ["log_pct_adv30", "hist_stc_spread_bps"]
    est = LinearRegression().fit(X[feats], [2.0, 4.0, 9.0, 1.5])
    return tm.TcaModel(
        "toy_linear", "sklearn", feats, estimator=est, meta={"description": "toy", "role": "estimate"}
    )


def test_register_load_and_refuse(tmp_path) -> None:  # type: ignore[no-untyped-def]
    m = _sk_model()
    src = tmp_path / "models"
    src.mkdir()
    joblib.dump(m, src / "toy_linear.joblib")
    (sha,) = tm.register(src, tmp_path / "lake")
    cards = tm.latest_by_name(tmp_path / "lake")
    assert [c["name"] for c in cards] == ["toy_linear"] and cards[0]["role"] == "estimate"
    X = design_matrix(_frame()).to_pandas()
    assert tm.load(sha, tmp_path / "lake").predict(X) == pytest.approx(m.predict(X))
    # a changed file no longer matches its hash
    (tmp_path / "lake" / "models" / "tca_cost" / f"{sha}.joblib").write_bytes(b"x")
    with pytest.raises(DataMissingError):
        tm.load(sha, tmp_path / "lake")
    joblib.dump({"not": "a model"}, src / "bad.joblib")
    with pytest.raises(DataMissingError):
        tm.register(src / "bad.joblib", tmp_path / "lake")


def test_ensemble_and_log_models() -> None:
    X = design_matrix(_frame()).to_pandas()
    a, b = _sk_model(), _sk_model()
    e = tm.TcaModel("ens", "ensemble", a.features, members=[a, b])
    assert e.predict(X) == pytest.approx(a.predict(X))
    lg = tm.TcaModel("lg", "sklearn", a.features, estimator=a.estimator, target="log", smear=1.5)
    assert lg.predict(X) == pytest.approx(np.exp(a.predict(X)) * 1.5)


def test_compare_weights_by_executed_dollars_and_finds_the_closest() -> None:
    preds = pl.DataFrame(
        {
            "pm_order_id": ["a", "b", "c", "d"],
            "date": [date(2026, 6, 1)] * 4,
            "ticker": ["X"] * 4,
            "side": ["BUY"] * 4,
            "exec_notional": [3e6, 1e6, 1e6, 1e6],
            "pct_adv": [0.01] * 4,
            "main_strategy": ["ALGO_TWAP", "ALGO_TWAP", "ALGO_TWAP", "MOC"],
            "size_bucket": ["1-5%"] * 4,
            "start_bucket": [0, 0, 0, None],
            "execution_bps": [10.0, 2.0, 4.0, 7.0],
            "applicable": [True, True, True, False],
            "has_features": [True, True, True, True],
            "pred__good": [9.0, 3.0, 4.0, None],
            "pred__bad": [2.0, 2.0, 2.0, None],
            "pred__hgb_q10": [1.0, 1.0, 1.0, None],
        }
    )
    cards = [
        {"name": "good", "sha256": "1"},
        {"name": "bad", "sha256": "2"},
        {"name": "hgb_q10", "sha256": "3", "role": "range"},
    ]
    out = tm.compare(preds, cards, actual="arrival")
    assert (
        out["actual"] == "arrival"
        and out["compared"] == 3
        and out["not_continuous"] == 1
        and out["best"] == "good"
    )
    g = {m["name"]: m for m in out["models"]}
    assert set(g) == {"good", "bad"}  # the range model is not ranked as an estimate
    assert g["good"]["actual_bps"] == pytest.approx((3 * 10 + 2 + 4) / 5)
    assert g["good"]["mae_bps"] == pytest.approx((3 * 1 + 1 + 0) / 5)
    assert g["bad"]["bias_bps"] == pytest.approx(2.0 - 36 / 5)
    assert g["good"]["closest_share"] == pytest.approx(2 / 3)
    assert out["orders_detail"][0]["pm_order_id"] == "a" and out["orders_detail"][0]["closest"] == "good"


def test_register_skips_builtin_formulas(tmp_path) -> None:  # type: ignore[no-untyped-def]
    src = tmp_path / "models"
    src.mkdir()
    joblib.dump(tm.builtin_models()[0][1], src / "simp_t1.joblib")
    joblib.dump(_sk_model(), src / "toy_linear.joblib")
    tm.register(src, tmp_path / "lake")
    models = tm.available_models(tmp_path / "lake")
    names = [c["name"] for c, _ in models]
    assert names.count("simp_t1") == 1 and "toy_linear" in names
    t1_card, t1 = next((c, m) for c, m in models if c["name"] == "simp_t1")
    assert t1_card["sha256"] == "builtin:simp_t1" and t1.formula == "simp_t1"  # SIMP's own formula is used


def test_compare_against_the_interval_vwap() -> None:
    preds = pl.DataFrame(
        {
            "pm_order_id": ["a", "b"],
            "date": [date(2026, 6, 1)] * 2,
            "ticker": ["X"] * 2,
            "side": ["BUY"] * 2,
            "exec_notional": [1e6, 1e6],
            "pct_adv": [0.01] * 2,
            "main_strategy": ["ALGO_VWAP"] * 2,
            "size_bucket": ["1-5%"] * 2,
            "start_bucket": [0, 0],
            "execution_bps": [-80.0, 95.0],  # the day's price move dominates
            "vwap_cost_bps": [4.0, None],  # no interval VWAP: left out
            "applicable": [True, True],
            "has_features": [True, True],
            "pred__m": [5.0, 5.0],
        }
    )
    out = tm.compare(preds, [{"name": "m", "sha256": "1"}])
    assert out["actual"] == "vwap" and out["compared"] == 1
    assert out["models"][0]["actual_bps"] == pytest.approx(4.0) and out["models"][0][
        "mae_bps"
    ] == pytest.approx(1.0)


def test_a_model_that_cannot_load_is_skipped_not_fatal(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    src = tmp_path / "models"
    src.mkdir()
    joblib.dump(_sk_model(), src / "toy_linear.joblib")
    tm.register(src, tmp_path / "lake")
    tm._MODELS.clear()

    def broken(sha: str, root) -> tm.TcaModel:  # type: ignore[no-untyped-def]
        raise OSError("libomp.dylib not found")

    monkeypatch.setattr(tm, "load", broken)
    names = [c["name"] for c, _ in tm.available_models(tmp_path / "lake")]
    assert names == ["simp_t1"] and "libomp" in tm.SKIPPED["toy_linear"]


def test_daily_models_need_no_history_and_history_models_do() -> None:
    X = design_matrix(_frame()).to_pandas()
    daily = tm.TcaModel(
        "d", "sklearn", ["log_pct_adv30", "start_bucket"],
        estimator=LinearRegression().fit(X[["log_pct_adv30", "start_bucket"]], [2.0, 4.0, 9.0, 1.5]),
    )  # fmt: skip
    assert not tm.needs_history(daily) and tm.needs_history(_sk_model())  # hist_stc_spread_bps
    assert not tm.needs_history(tm.builtin_models()[0][1])
    assert tm.needs_history(tm.TcaModel("s", "formula", [], formula="sqrt_law"))
    assert tm.needs_history(tm.TcaModel("e", "ensemble", [], members=[daily, _sk_model()]))
    # an order with no 30-minute history still gets every daily input
    no_hist = design_matrix(
        _frame().drop("hist_stc_volume", "hist_stc_spread_bps", "hist_stc_depth_shares", "hist_stc_vol_bps")
        .with_columns(pl.lit(4.0).alias("spread_bps_lag1"))
    ).to_pandas()  # fmt: skip
    assert no_hist["log_pct_adv30"].notna().all() and no_hist["spread_ticks_lag1"].notna().all()
    assert no_hist["log_participation"].isna().all()
    assert np.isfinite(daily.predict(no_hist)).all()


def test_closest_overall_needs_the_model_to_price_most_orders() -> None:
    n = 10
    preds = pl.DataFrame(
        {
            "pm_order_id": [str(i) for i in range(n)],
            "date": [date(2022, 8, 1)] * n,
            "ticker": ["X"] * n,
            "side": ["BUY"] * n,
            "exec_notional": [1e6] * n,
            "pct_adv": [0.01] * n,
            "main_strategy": ["ALGO_TWAP"] * n,
            "size_bucket": ["1-5%"] * n,
            "start_bucket": [0] * n,
            "execution_bps": [5.0] * n,
            "vwap_cost_bps": [5.0] * n,
            "applicable": [True] * n,
            "has_daily": [True] * n,
            "has_history": [True] + [False] * (n - 1),
            "pred__daily": [7.0] * n,  # every order, 2 bps off
            "pred__hist": [5.0] + [None] * (n - 1),  # exact, but on one order only
        }
    )
    out = tm.compare(preds, [{"name": "daily", "sha256": "1"}, {"name": "hist", "sha256": "2"}])
    g = {m["name"]: m for m in out["models"]}
    assert g["hist"]["coverage"] == pytest.approx(0.1) and g["hist"]["mae_bps"] == pytest.approx(0.0)
    assert out["best"] == "daily" and out["daily_only"] == n - 1


def test_a_damaged_prediction_cache_is_rebuilt(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from simp.analytics.tca_models import _read_cache, _write_cache

    path = tmp_path / "cache" / "run.parquet"
    df = pl.DataFrame({"pm_order_id": ["a"], "pred__x": [1.5]})
    assert _read_cache(path) is None
    _write_cache(path, df)
    assert _read_cache(path).equals(df)  # type: ignore[union-attr]
    path.write_bytes(path.read_bytes()[:-9] + b"PAR1")
    assert _read_cache(path) is None
    _write_cache(path, df)
    assert _read_cache(path).equals(df)  # type: ignore[union-attr]
    assert [p.name for p in path.parent.iterdir()] == ["run.parquet"]
