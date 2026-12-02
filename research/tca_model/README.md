# TCA regression model

Guide: [docs/tca-regression.md](../../docs/tca-regression.md).

| Notebook | Runs | Does |
|---|---|---|
| `01_tca_target_from_l3_fast_v2.ipynb` | BMLL Data Lab, with `tca_l3_plan.csv` (`simp lab tca-plan`) | rebuilds the L3 book every minute and prices TWAP parent orders from 13 start times (one per 30-minute bucket) to the close, 8 sizes, both sides; returns `simp_tca_target.zip` (bps and share counts only) |
| `02_baseline_regression.ipynb` | locally, on `tca_dataset.parquet` (`simp data tca-dataset`) | square-root-law and spread × participation regressions, out-of-time test, risk check |
| `03_model_zoo.ipynb` | locally, in `backend`'s environment | every cost model (SIMP's T1 formula, square-root law, linear, log-linear, splines, random forest, gradient boosting ×3 + 10/50/90% ranges, LightGBM/XGBoost if installed, MLP, ensemble) on later days and unseen names; one file per model in `models/` for `simp data register-tca-models` |

All are generated from `_build/` (edit the builder, then regenerate):

    python3 _build/build_01_target.py 01_tca_target_from_l3_fast_v2.ipynb      # reuses fill_model notebook 02's tagged cells
    python3 _build/build_02_regression.py 02_baseline_regression.ipynb
    python3 _build/build_03_models.py 03_model_zoo.ipynb

Offline test of notebook 01 against the Lab stub (Python 3.11, pandas 2.0.3, numpy 1.26), in an empty folder:

    PYTHONPATH=../fill_model/_build/stub_lab python ../fill_model/_build/run_notebook.py 01_tca_target_from_l3_fast_v2.ipynb 99
