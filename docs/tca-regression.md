# TCA regression: features, target and how to build the table

The data for a pre-trade cost model: what an order **worked from a start time to the close** costs, given what was
known before it started. The first model is a regression (the square-root law); gradient boosting and neural nets
use the same table later.

## The table

One row per parent order. Built by `simp data tca-dataset` (code: `backend/simp/data/stc_features.py`).

### Features (all known before the order starts)

| Column | Definition | Source | From |
|---|---|---|---|
| `hist_stc_vol_bps` | **Historic start-to-close volatility**: √(mean over the previous 30 sessions of Σ over buckets k ≥ start of ln(mid close_k / mid open_k)²) × 10⁴ | BMLL 30-minute `Open/Close\|Midpoint` | 2026-03-16 |
| `hist_stc_vol_pk_bps` | the same with Parkinson's high–low estimator per bucket | BMLL 30-minute `High/Low\|Midpoint` | 2026-03-16 |
| `hist_stc_spread_bps` | **Historic start-to-close spread**: mean over the previous 30 sessions of the time-weighted relative spread averaged over buckets k ≥ start | BMLL 30-minute `Spread\|RelTWA` | 2026-03-16 |
| `hist_stc_volume_frac` | mean share of the day's continuous primary-venue volume traded from the start to the close | BMLL 30-minute `ExecutedVolume` | 2025-01-15 |
| `adv30` | mean daily **consolidated** volume (CRSP) over the previous 30 sessions, today excluded; the Lab plan sizes orders on the same number | CRSP `dlyvol` | 2022 |
| `adv30_lit`, `adv20_lit`, `adv60_lit` | the same with BMLL's lit (addressable) volume, about 0.57 × `adv30` | `market_daily.volume` | 2022 |
| `pct_adv30` | **quantity / ADV30** | | |
| `participation_stc` | quantity / `hist_stc_volume`, the consolidated volume expected from the start to 15:59 = `hist_stc_volume_frac` × ADV30 × (1 − `close_auction_share30`) | | |
| `close_auction_share30` | mean over the previous 30 sessions of closing auction volume / CRSP volume | BMLL + CRSP | 2022 |
| `spread_over_vol` | `hist_stc_spread_bps / hist_stc_vol_bps` | | |
| `sigma_cc_20d_bps` | standard deviation of the previous 20 daily returns | CRSP | 2022 |
| `vol_intraday_lag1_bps`, `spread_bps_lag1`, `sweep_100k_bps_lag1` | the previous day's BMLL volatility, spread, and cost to sweep $100k | BMLL daily | 2022 |
| `price_lag1`, `mcap_lag1`, `ret_lag1` | previous close, market cap, return | CRSP | 2022 |
| `start_bucket`, `start_min`, `side` | when the order starts (bucket 0 = 09:30) and its side | the order | |

"Previous 30 sessions" means the last 30 sessions with 30-minute data before the order's day; at least 10 are
required (`has_stc_history`). BMLL's 30-minute **book** metrics (midpoints, spreads, depth) start 2026-03-02
and cover ~80% of names; only the volumes go back to 2025-01-01. So the table covers orders from 2026-03-16 to
the snapshot's end (2026-06-30 now). If bucket 0 (09:30–10:00) has no midpoints on a day, its term is
ln(mid open of bucket 1 / opening price)²; with no opening price either, the 09:30 start has no history
that day.

### Target

**`is_bps`**: slippage against the arrival mid, positive = cost:

> side × (average fill price − arrival mid) / arrival mid × 10⁴

It splits into `crossing_bps` (child prices against the mid at the time they traded: spread and depth) and
`drift_bps` (the mid's move from arrival to the children: timing). Also in the table: `slip_close_bps`,
`slip_vwap_bps`, `is_over_vol` (= `is_bps / hist_stc_vol_bps`), and checks (`beyond_depth_frac`,
`book_agree_share`).

**Where it comes from.** SIMP has no real fills, so the target is produced in the BMLL Data Lab by
`research/tca_model/01_tca_target_from_l3_fast_v2.ipynb`. It rebuilds the visible order book every minute from L3 and works
hypothetical TWAP orders (one marketable child a minute until 15:59) at 13 start times (one per 30-minute bucket) × 8 sizes (0.05–10 % of
ADV30) × buy / sell. The book is the real one, so spread, depth and timing costs are real.

It is one venue's book (the listing exchange: ~10% of consolidated volume), while orders are sized on
consolidated ADV30. So each child takes `venue_share` of its shares from it: the venue's share of **lit**
volume (`derived/venue_share`, ~30% NYSE, ~40% Nasdaq). That assumes the order is split across lit venues in
proportion to their volume, each with a book shaped like this one, and gets no dark or off-exchange fills.
Resting orders more than 10% through the touch are not depth; shares the band cannot fill are
`beyond_depth_frac`.

What it leaves out: other traders reacting to our orders, and a child depleting the book for the next one. So
it **understates the lasting impact of large orders**. Real fills replace `is_bps` later; the features and
notebooks stay the same.

## How to build it

The table covers every day with 30-minute book data (from 2026-03-02) up to the snapshot's end, which is
CRSP's last date. Steps 1–5 extend the data past the current end; skip them if CRSP has nothing newer.

1. **CRSP to the latest date WRDS has.** In `backend`:

        uv run simp data pull --source live --crsp-only --start 2022-03-01 --end 2026-11-30

   It prints `crsp_last_date`: call it LAST. If LAST is the snapshot's current end, go to step 6.

2. **The ISIN list for the new months:** `uv run simp data export-isins --out ../lake_staging/isins.csv`

3. **BMLL for the new months, into a new folder.** In `backend/connectors/bmll_puller` (LAST from step 1):

        uv run python puller.py --isins ../../../lake_staging/isins.csv --start 2026-07-01 --end LAST --out ../../../lake_staging/bmll_ext
        uv run python puller.py --fill --fill-30m --start 2026-07-01 --end LAST --out ../../../lake_staging/bmll_ext

   A new folder, because saved batches are keyed by listings rather than dates: the puller refuses to pull
   other dates into a folder that holds a pull.

4. **Merge it into the main folder** (rows of the new pull replace overlapping dates; originals kept in
   `_before_merge/`):

        uv run python puller.py --merge ../../../lake_staging/bmll_ext --out ../../../lake_staging/bmll

5. **Register and rebuild.** In `backend` (not in `bmll_puller`: the path is relative):

        uv run simp data register-bmll ../lake_staging/bmll
        uv run simp data pull --source live --reuse-crsp --start 2022-03-01 --end LAST

6. **Make the Lab plan**: every name with start-to-close history on every such day, with FIGI, BMLL
   ticker, ADV30 and venue share (`--days N` / `--names N` for a smaller sample). It prints the ticker-days and
   an estimate of the Lab time:

        uv run simp lab tca-plan --out ../research/tca_model/tca_l3_plan.csv

7. **Run the target notebook in the Data Lab.** Upload `research/tca_model/01_tca_target_from_l3_fast_v2.ipynb` and
   `tca_l3_plan.csv` to the same folder, Run All, download `simp_tca_target.zip`. It must print
   `plan {'source': 'tca_l3_plan.csv', ...}`; `built-in pilot` means the plan file is not next to the notebook.
   Each ticker-day is saved to BMLL storage (`/simp_tca`) as it finishes: if the run stops, Run All again and it
   carries on. Days from an older notebook version or from the pilot are made again.

8. **Build the table.** In `backend`:

        uv run simp data tca-dataset --targets ~/Downloads/simp_tca_target.zip --out ../research/tca_model/tca_dataset.parquet

9. **Fit the baseline.** `uv run --with jupyterlab jupyter lab ../research/tca_model/02_baseline_regression.ipynb`

10. **Fit the model zoo.** In `backend` (scikit-learn is a SIMP dependency, so the notebook trains with the exact
    versions SIMP loads): `uv run --with jupyterlab jupyter lab ../research/tca_model/03_model_zoo.ipynb`, Run All.
    It saves one file per model in `research/tca_model/models/` and `scoreboard.csv`.

11. **Register them in SIMP:** `uv run simp data register-tca-models ../research/tca_model/models`
    (`uv run simp data tca-models` lists them). Every run's TCA tab then shows **Pre-trade cost models vs
    realised**.

## The model zoo (notebook 03, December 2026)

Same table, split and scoring for every model: trained on 2M orders of 408 names before 2026-08-12, tested on 1M
later-day orders of those names and 732k orders of 102 names never seen. "Falls with size": share of orders whose
predicted cost drops somewhere as the same order grows from 0.05% to 10% of ADV30 (a pre-trade model must not).

| Model | R² later days | R² unseen names | Mean abs error | Bias | Falls with size |
|---|---|---|---|---|---|
| `mlp` (neural net) | 0.746 | 0.731 | 1.76 bps | +0.03 | 12.8% |
| `xgboost` (gamma, monotone) | 0.722 | 0.657 | 2.06 | +0.60 | 0% |
| `lightgbm` (gamma, monotone) | 0.717 | 0.653 | 2.10 | +0.64 | 0% |
| `hgb_poisson` | 0.642 | 0.491 | 2.05 | +0.42 | 0% |
| `hgb_gamma` | 0.706 | 0.634 | 2.13 | +0.70 | 0% |
| `random_forest` | 0.703 | 0.616 | 2.13 | +0.76 | 1.4% |
| `ensemble` (mean of the five boosting models) | 0.717 | 0.637 | 2.12 | +0.56 | 0% |
| `splines` (GAM) | 0.398 | 0.480 | 2.65 | +0.18 | 44.6% |
| `hgb_squared` | 0.692 | 0.582 | 2.69 | +0.43 | 0% |
| `loglinear` | 0.182 | 0.194 | 3.75 | −0.12 | 0% |
| `spread_participation` | 0.348 | 0.183 | 4.08 | +1.14 | 82.7% |
| `sqrt_law` | 0.031 | 0.015 | 5.27 | +1.14 | 0% |
| `simp_t1` (SIMP today) | −2.50 | −3.55 | 20.07 | +18.6 | 0% |

Ranges: the 10/50/90th-percentile boosting models put 17% / 57% / 90% of actual costs below them (ideal 10/50/90):
the upper bound is right, the lower one too high.

- **SIMP's T1 formula predicts about 3× the replayed cost** (20 bps too high on average). Read with care: the replay
  has no market impact feedback, so it understates the lasting impact of large orders, while T1's square-root
  coefficient is calibrated on real executions. The truth for large orders lies between; real fills will tell.
- **The neural net is the most accurate but breaks "bigger costs more"** for 13% of orders; among models that never
  do, **`xgboost` is best** (R² 0.722 / 0.657, error 2.06 bps), then LightGBM; `hgb_poisson` has a marginally lower
  error (2.05) but a much lower R².
- **Depth features did not help.** Gradient boosting (gamma) on the same split with and without historic depth at the
  touch, child size / depth and the cancel ratio: R² 0.706 vs 0.711 (later days), 0.634 vs 0.650 (unseen names),
  error 2.13 vs 2.13 bps. Yesterday's cost to sweep $100k and dollar ADV already carry that information.

### Models on daily inputs only (price any date)

The models above read the 30-minute start-to-close history, which BMLL has from 2026-03 only, so SIMP runs before
2026-03-16 get no estimate from them. `hgb_gamma_daily`, `lightgbm_daily`, `xgboost_daily` and `ensemble_daily` use
only daily inputs (`simp.data.stc_features.DAILY_FEATURES`: ADV30, the previous day's spread, sweep cost and intraday
volatility, 20-day volatility, price, market cap, the closing auction's share, start time), so they price orders on
any date from 2022. Same training orders and test:

| Model | R² later days | R² unseen names | Mean abs error | Bias | Falls with size |
|---|---|---|---|---|---|
| `ensemble_daily` | 0.722 | 0.702 | 2.09 bps | +0.48 | 0% |
| `xgboost_daily` | 0.712 | 0.688 | 2.13 | +0.57 | 0% |
| `hgb_gamma_daily` | 0.713 | 0.669 | 2.18 | +0.69 | 0% |
| `lightgbm_daily` | 0.705 | 0.709 | 2.05 | +0.19 | 0% |

They match or beat the history-based models, clearly so on names never seen: the 30-minute history adds nothing the
daily inputs do not already carry (as the depth features before). Applied to 2022 they assume costs relate to these
inputs as in 2026. On the run "T2 real intraday liquidity, Q3 2022" (real intraday data; 550 continuous orders),
against the interval VWAP: realised +2.7 bps; `xgboost_daily` predicted 5.7 (mean abs error 18.1 bps, closest on 46%
of orders), SIMP's T1 formula 39.1 (error 41.8, closest on 2%).

## In SIMP: every model against the realised cost

`simp/analytics/tca_models.py` loads SIMP's own T1 formula (`simp_t1`, built in) and the newest registration of each
model name (`models/tca_cost/<sha256>.joblib` in the lake, with a JSON card: description, Lab test scores, whether
the cost rises with size). For a run (`GET /api/runs/{id}/tca/cost-models`) it takes each parent order's main trader
order (start time → start bucket, strategy), builds the features with the **same** `design_matrix` the notebooks
train on, from the run's own lake snapshot, and predicts with every model. The result is cached in the lake per run
and model set.

| Shown per model | Meaning |
|---|---|
| Predicted / realised | executed-$-weighted mean prediction, and the realised `execution_bps` (average fill vs arrival, fees excluded: the models' target) |
| Bias, mean abs error | prediction minus realised; mean absolute error, both $-weighted |
| Closest on | share of orders where this model's prediction was the nearest |
| Lab test R² | the model's score on the Lab target (later days / unseen names) |
| Rises with size | whether the cost can only grow with the order (needed for pre-trade use) |

Only continuous orders are compared (HIGH_TOUCH and the VWAP/TWAP/POV/IS algos); auction, principal and internal
cross orders are not what the models were trained on. The realised cost is shown two ways: **against the interval
VWAP** (default: the day's price move mostly cancels, so per-order closeness means something) and **against
arrival** (the models' own definition, but each order also carries a price move of often ±100 bps that no cost model
predicts). The features are market history, so when a run's own snapshot has no usable 30-minute data (pulled before
the bucket-stamp fix) the newest snapshot provides them, and the panel says so. Below the run's comparison, the
**Lab leaderboard** shows every model's held-out score, run or no run.

Each model prices the orders it has inputs for: daily-input models every continuous order, history-based ones only
orders from 2026-03-16 ("Orders priced"). Bias and error are on each model's own orders; "closest" ranks only models
that priced at least 90% of them.

**One order** (`GET /api/orders/{pm_order_id}/cost-models`): clicking a bubble in "Cost vs Q / auction volume", or an
order in the panel's Orders view, opens its timeline. There the intraday chart shows each model's implied average
fill price (arrival moved by its estimate) as a dotted line: the best model in the Lab, the closest on this order and
SIMP's T1 are on, the rest can be switched on in the legend; the 10–90% range is a band when the order has the
30-minute history. A table lists every model's estimate, implied price and miss. Orders whose largest leg is an
auction (MOC/LOC), principal or internal cross show why there is no estimate (a smaller continuous leg is not priced
on its own yet).

**Which runs make a fair test.** On the runs in the lake in December 2026, none did: the T1 runs grade against T1's
own formula, the index-fund runs trade almost entirely in the closing auction (8 of 21,771 orders comparable), and
the T2 run with orders in the window ("R5 TCA known-answer") has planted test costs hundreds of bps from the market.
A fair one: execution model T2 (real intraday data; `simp data export-t2-needs` and the puller's `--t2-needs` stage),
a window inside 2026-03-16 to 2026-09-30, and continuous algo strategies (TWAP/VWAP/POV) in the desk policy. **In a T1 run the realised cost is SIMP's T1 formula, so
`simp_t1` is close by construction** (the panel says so): compare the models on a T2 run, which replays real
intraday data, or by their Lab test scores.

LightGBM and XGBoost are SIMP dependencies; on macOS they need `brew install libomp` (in the setup steps). A
registered model that cannot load on a machine is skipped (the API lists it under `skipped_models`), not fatal.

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

## Results on the real table (December 2026)

14.24 million parent orders (510 names, 137 days, 2026-03-16 to 2026-09-30; 0.26% dropped where the venue's book
held only far-off placeholder quotes). Test: the last quarter of the days (from 2026-08-12), on names seen in
training and on 102 names never seen.

| Model (notebook) | R², later days | R², unseen names | Mean abs. error | Mean predicted / actual |
|---|---|---|---|---|
| Square-root law, σ_stc·√(Q/ADV30) (02) | 0.03 | | 5.1 bps | |
| Spread × participation, linear (02/03) | 0.32 | 0.35 | 4.05 bps | 7.6 / 6.5 |
| Gradient boosting, squared error (03) | 0.69 | 0.64 | 2.61 bps | 7.0 / 6.5 |
| Gradient boosting, gamma (03) | 0.70 | 0.69 | 2.08 bps | 7.2 / 6.5 |
| Neural net, MLP on log cost (03) | 0.71 | 0.72 | 1.75 bps | 6.5 / 6.5 |

- **Risk is calibrated**: the standard deviation of the drift matches `σ_stc / √3` within ±6% in most volatility
  deciles (16% higher in the most volatile one); an 80% range `cost ± 1.28 σ_stc/√3` holds 84% of actual IS.
- **The cost is not a square-root law in volatility**: the replay's cost is the spread plus walking the real book,
  so it scales with the spread and the order's participation, and the volatility term adds almost nothing.
- **What the boosting model uses** (permutation importance): dollar ADV 33%, participation 19%, start time 19%,
  the previous day's cost to sweep $100k 13%, the share of the day's volume left 10%. Spread itself scores low
  only because the sweep cost and dollar ADV carry the same information.
- **The pick is gradient boosting (gamma)**: the neural net scores slightly better, but its cost *falls* as the
  order grows for 13.5% of orders (boosting: 0%, by construction), which a pre-trade cost model cannot do.
  Median predicted cost by size (0.05% → 10% ADV): boosting 2.9 → 11.3 bps, neural net 3.0 → 8.9 bps.
- **Bias**: boosting overpredicts the test period by about 0.7 bps (costs were lower in August–September than in
  training), most at 10% ADV and late starts; the 10th-percentile model is too high (17% of costs fall below it).

## Charging a learned cost in a run

By default T1 charges continuous orders SIMP's formula (½ spread + Y σ √(Q/ADV)), and T2 replays real minute data
(each slice at the real minute mid, crossing slices pay the half-spread, nothing for size). A run can charge a learned
model instead: on **New run → Execution model → T1 or T2 → Cost model**, or in a config:

    "cost": {"model": "learned", "learned": "ensemble_daily", "learned_add_t1_impact": false}

| | What happens |
|---|---|
| Which orders | TWAP, VWAP, POV, IS and high-touch trader orders; auction, principal and internal-cross orders keep their own models |
| The charge, T1 | the model's predicted cost for each trader order (its start time, size, side, name, date), times the broker's impact multiplier when broker profiles are on. With a fill model, the spread is charged per crossing fill, so the model contributes its cost beyond half the spread |
| The charge, T2 (hybrid) | the replay is unchanged (same slices, minute prices and fills); each **crossing** slice also pays the model's cost beyond the half-spread, max(learned − ½ spread, 0) × the broker's impact multiplier: the expected cost of walking deeper than the touch. Passive and dark slices keep their replay price. Fills carry `learned_bps`, `learned_depth_bps` and `learned_charged_bps` |
| Pinned | the newest registration of the name is pinned by sha256 when the run is submitted (`cost.learned_sha`, also in the run's data hashes), so a replay charges the identical model |
| Fallback | a trader order the model cannot price (no daily inputs, or a model reading the 30-minute history on a day before it) is charged the formula (T1) or stays plain replay (T2) and is flagged `COST_MODEL_FALLBACK`; the run summary's `cost_model` gives priced and fallback counts and `charged_as` |
| `learned_add_t1_impact` | also charges T1's participation impact on top (T2: on every slice): the models learned from replays without market-impact feedback, so they understate large orders' lasting impact |

Use a daily-input model (`ensemble_daily`, `lightgbm_daily`, `xgboost_daily`, `hgb_gamma_daily`) for runs before
2026-03-16. On July 2022 with the algo desk policy, the formula charged continuous orders 5.9 bps (executed-$
weighted) and `ensemble_daily` 1.3 bps; 62 trader orders were priced by the model, 2 fell back. A learned run's
realised costs come from that model, so in its TCA panel that model is "closest" by construction.

T2 hybrid, checked in memory against the two plain T2 runs (Dec 2026; cost vs arrival, executed-$ weighted):

| Window | Plain T2 | Hybrid `ensemble_daily` | Crossing share of $ | Priced / fallback |
|---|---|---|---|---|
| July 2022 (Q3 2022 run's config) | 15.2 bps | 17.1 bps | 71% | 744 / 0 |
| April 2026 (T2 Run - test's config, queue fill model) | 32.6 bps | 34.2 bps | 62% | 492 / 0 (`xgboost`, which reads the 30-minute history: 488 / 4) |

The model's mean prediction is ~4.9 bps; less the half-spread, ~0.5–1.2 bps a trader order is beyond the touch,
so the hybrid adds ~1.5–2 bps. A hybrid run's realised costs partly come from its model, so the TCA panel warns,
and plain T2 runs remain the fair test of the models. On the plain T2 runs so far, the daily models come
closest against the interval VWAP (April–Sept 2026 run: MAE 12.6–12.7 bps against simp_t1's 25.3; Q3 2022: 18 vs
42).

Code: `simp/execution/learned_cost.py` (batch prediction per session), `Executor._learned_imp` (T1) and
`Executor._t2_learned` (T2) in `simp/execution/models.py`, `resolve_cost_model` in `simp/runs/orchestrator.py`; tests in
`backend/tests/test_learned_cost.py`.

## Checks

- `backend/tests/test_tca_regression.py`: the features use only earlier sessions, ADV30 is consolidated volume
  without the day and equals the plan's, they shrink as the start moves later, the 09:30 bucket's volume counts
  and its variance falls back to the opening price, 30-minute data one bucket late is refused, the plan gives
  names their own eligible days and a venue share, the Lab zip joins correctly.
- **First real run (Nov 2026), and what it found.** 702 ticker-days, book agreement 100%, but: (1) the 30-minute
  bucket stamps were read as starts (one bucket late, 15:30–16:00 lost), (2) book metrics exist only from
  2026-03-02, so 2025 orders had no history, (3) orders walked one venue's book for their whole size (costs up to
  7 million bps), (4) the plan's ADV30 (CRSP) and the features' (BMLL lit) differed by ~1.7×, (5) all names
  shared the same 8 days. All five are fixed; the target is version 2.
- Notebook 01 has self-tests on a hand-built book, and reports for each ticker-day the share of minutes where the
  rebuilt book's best prices match BMLL's (`book_agree_share`).
