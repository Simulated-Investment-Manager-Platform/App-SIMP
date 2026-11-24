# TCA regression: features, target and how to build the table

The data for a pre-trade cost model: what an order **worked from a start time to the close** costs, given what was
known before it started. The first model is a regression (the square-root law); gradient boosting and neural nets
use the same table later.

## The table

One row per parent order. Built by `simp data tca-dataset` (code: `backend/simp/data/stc_features.py`).

### Features (all known before the order starts)

| Column | Definition | Source | From |
|---|---|---|---|
| `hist_stc_vol_bps` | **Historic start-to-close volatility**: √(mean over the previous 30 sessions of Σ over buckets k ≥ start of ln(mid close_k / mid open_k)²) × 10⁴ | BMLL 30-minute `Open/Close\|Midpoint` | ~2025-02-14 |
| `hist_stc_vol_pk_bps` | the same with Parkinson's high–low estimator per bucket | BMLL 30-minute `High/Low\|Midpoint` | ~2025-02-14 |
| `hist_stc_spread_bps` | **Historic start-to-close spread**: mean over the previous 30 sessions of the time-weighted relative spread averaged over buckets k ≥ start | BMLL 30-minute `Spread\|RelTWA` | ~2025-02-14 |
| `hist_stc_volume_frac` | mean share of the day's continuous primary-venue volume traded from the start to the close | BMLL 30-minute `ExecutedVolume` | ~2025-02-14 |
| `adv30` | mean daily volume over the previous 30 sessions (today excluded) | `market_daily.volume` | 2022 |
| `pct_adv30` | **quantity / ADV30** | | |
| `participation_stc` | quantity / (`hist_stc_volume_frac` × ADV30): share of the volume expected while the order works | | |
| `spread_over_vol` | `hist_stc_spread_bps / hist_stc_vol_bps` | | |
| `adv20`, `adv60` | as ADV30, 20 / 60 sessions | `market_daily` | 2022 |
| `sigma_cc_20d_bps` | standard deviation of the previous 20 daily returns | CRSP | 2022 |
| `vol_intraday_lag1_bps`, `spread_bps_lag1`, `sweep_100k_bps_lag1` | the previous day's BMLL volatility, spread, and cost to sweep $100k | BMLL daily | 2022 |
| `price_lag1`, `mcap_lag1`, `ret_lag1` | previous close, market cap, return | CRSP | 2022 |
| `start_bucket`, `start_min`, `side` | when the order starts (bucket 0 = 09:30) and its side | the order | |

"Previous 30 sessions" means the last 30 sessions with 30-minute data before the order's day; at least 10 are
required (`has_stc_history`). BMLL keeps 30-minute history from 2025-01-01 only.

### Target

**`is_bps`**: slippage against the arrival mid, positive = cost:

> side × (average fill price − arrival mid) / arrival mid × 10⁴

It splits into `crossing_bps` (child prices against the mid at the time they traded: spread and depth) and
`drift_bps` (the mid's move from arrival to the children: timing). Also in the table: `slip_close_bps`,
`slip_vwap_bps`, `is_over_vol` (= `is_bps / hist_stc_vol_bps`), and checks (`beyond_depth_frac`,
`book_agree_share`).

**Where it comes from.** SIMP has no real fills, so the target is produced in the BMLL Data Lab by
`research/tca_model/01_tca_target_from_l3.ipynb`. It rebuilds the visible order book every minute from L3 and works
hypothetical TWAP orders (one marketable child a minute until 15:59) at 9 start times × 8 sizes (0.05–10 % of
ADV30) × buy / sell. The book is the real one, so spread, depth and timing costs are real. What it leaves out: other
traders reacting to our orders, and a child depleting the book for the next one. So it **understates the lasting
impact of large orders**. Real fills replace `is_bps` later; the features and notebooks stay the same.

## How to build it

1. **Pull the 30-minute data with midpoints and relative spread.** In `backend/connectors/bmll_puller` (stop a 30-minute
   pull still running first; finished daily batches are reused):

        uv run python puller.py --fill --fill-30m --start 2022-03-01 --end 2026-07-31 --out ../../../lake_staging/bmll

2. **Register it and rebuild the snapshot.** In `backend`:

        uv run simp data register-bmll ../lake_staging/bmll --only fill_behaviour --only book_30m
        uv run simp data pull --source live --reuse-crsp --start 2022-03-01 --end 2026-07-31

3. **Make the Lab plan** (100 names in 4 tick-size × ADV strata, 8 days each, from March 2025):

        uv run simp lab tca-plan --out ../research/tca_model/tca_l3_plan.csv

4. **Run the target notebook in the Data Lab.** Upload `research/tca_model/01_tca_target_from_l3.ipynb` and
   `tca_l3_plan.csv`, Run All, download `simp_tca_target.zip`. Results are saved to BMLL storage (`/simp_tca`) as each
   ticker-day finishes, so a wiped workspace only needs Run All again.

5. **Build the table.** In `backend`:

        uv run simp data tca-dataset --targets ~/Downloads/simp_tca_target.zip --out ../research/tca_model/tca_dataset.parquet

   Without `--targets` it writes the features alone, for every name, day and start bucket.

6. **Fit the baseline.** `uv run --with jupyterlab jupyter lab ../research/tca_model/02_baseline_regression.ipynb`

## The baseline (notebook 02)

| Model | Equation |
|---|---|
| Square-root law on `is_bps` | `is_bps = c + a · spread/2 + Y · σ_stc · √(Q/ADV30)` |
| The same on `crossing_bps` | expected cost without the timing noise; same expectation in a replay, far less noise |
| Scale-free | `is_bps / σ_stc = c + a · (spread/σ_stc)/2 + Y · √(Q/ADV30)` |
| Risk | standard deviation of `drift_bps` against `σ_stc / √3` (a TWAP's average price over the window) |

Out-of-time split (last quarter of the dates), standard errors clustered by day. On a synthetic table with a known
answer (a = 1, Y = 0.3), the model on `crossing_bps` recovered a = 1.006, Y = 0.300 (test R² 0.996); the model on
`is_bps` had R² 0.002, because the timing noise is ~40 times the cost; the risk ratio was 0.99–1.01.

## Checks

- `backend/tests/test_tca_regression.py`: the features use only earlier sessions, ADV30 excludes the day, they
  shrink as the start moves later, the Lab zip joins correctly.
- Notebook 01 has self-tests on a hand-built book, and reports for each ticker-day the share of minutes where the
  rebuilt book's best prices match BMLL's (`book_agree_share`).
