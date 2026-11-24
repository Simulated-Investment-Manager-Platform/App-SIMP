# Probability of fill in SIMP: method and results

A write-up of the fill-probability work for BMLL. **Status (2026-11-19): pilot results** (8 names × 4 days of
US L3). The full-sample numbers (56 names, 1,144 ticker-days) and the simulator check replace the tables marked
*pilot* once notebooks 02–04 have run on the full plan ([fill-probability-data.md](fill-probability-data.md), Route A).

## The question

SIMP's execution models (T1 daily, T2 tick replay) used to fill every passive child order. That overstates
the saving from resting orders, and it hides the cost of the orders that never fill. SIMP needs P(fill) for an
order of a given size, posted at a given book level, at a given time of day, for a given horizon. Its simulated
orders do **not** cancel, unlike most real orders.

## What was built

| Layer | Model | Data |
|---|---|---|
| 1 | `bmll_empirical`: BMLL's daily `FillProbability` by side and level, converted to the rate for an order that stays, shaped through the day by execution rates | BMLL daily and 30-minute metrics |
| 2 | `queue`: queue depletion (compound-Poisson executions against the queue ahead, plus price trade-through), calibrated each day to layer 1's rate; adds size, horizon and time-of-day dependence | same |
| 3 | `surface`: a discrete-time hazard model (gradient boosting per time bin) trained in the BMLL Data Lab on L3, exported as a lookup table SIMP interpolates | BMLL L3 (`incremental_book_L3`) in the Lab |
| 4 | Check: never-cancelling probe orders replayed in `bmll2.simulation` | BMLL L3 + simulator in the Lab |

All of it runs inside the Data Lab. Only aggregates come back: probability tables and validation statistics, with
no order-level data.

## Finding 1: BMLL's FillProbability counts cancelled orders as misses *(pilot)*

For each ticker-day, side and level 1–5, we measured four 60 s rates from L3 and compared them with BMLL's daily
metric:

| Definition | Mean absolute error vs BMLL | Correlation |
|---|---|---|
| **complete fill, cancels count as misses (naive)** | **0.016** | **0.93** |
| any fill, naive | 0.017 | 0.93 |
| complete fill, if the order stays (Kaplan–Meier) | 0.196 | 0.80 |
| any fill, if the order stays | 0.200 | 0.80 |

So `FillProbability` is the naive share. An order that stays fills far more often:

| Level | BMLL (naive) | If the order stays | Ratio |
|---|---|---|---|
| 1 | 10.8% | 44.1% | 4.1 |
| 2 | 4.8% | 30.6% | 6.4 |
| 3 | 3.4% | 21.1% | 6.2 |
| 4 | 2.4% | 14.7% | 6.1 |
| 5 | 1.9% | 10.7% | 5.6 |

SIMP converts with these ratios (`STAY_UPLIFT`). Notebook 03 v2 re-measures them on the full sample.

## Finding 2: most real orders are cancelled within a minute *(pilot)*

77–97% of orders posted in continuous trading were cancelled or modified within 60 s. On Nasdaq, a replace gives
the order a new id and costs it its priority (about 2.1 million a day for AAPL). This is why the naive and stays
rates differ so much. It also raises the question the simulator check answers: do the orders that stay behave like
Kaplan–Meier assumes, or do fast cancels carry information?

## Finding 3: what drives P(fill) *(pilot, Kaplan–Meier, full fill within 60 s at the best price)*

- **Name:** from 17% (MTD) and 20% (AZO) to 71% (JPM).
- **Horizon:** for AZO, 9% within 10 s, 25% within 60 s, 52% within 300 s.
- **Queue ahead:** for AAPL, 25% with no one ahead, 7% with 500–2k shares, 0.7% with 2k–10k.
- **Time of day:** 54% at the open, about 43% midday, 65% into the close.
- **Size:** orders of 100 shares or fewer fill *less* often than 100–500-share ones (48% vs 60%). This is probably
  information in fast cancels; the simulator check tests it.

## Finding 4: the first ML model ranks well but needs name anchoring *(pilot, model v1)*

Model v1 had a C-index of 0.78–0.91, better than a lookup table, but on held-out names its calibration ranged from
good (ECE 0.01 for AZO) to poor (0.26 for KO). With 8 names it cannot learn what makes names differ. v2 feeds each
name's own naive fill rate (BMLL publishes it for every name and day) and scale-free inputs: queue in minutes of
flow, and size relative to the mean order. It is validated on 6 folds of held-out names, and it ships only if its
median by-name calibration error at 60 s is ≤ 0.05 and beats both the lookup table and the corrected layer 1.

## Results on the full sample

*To be filled from `simp_fill_model.zip` (ship test, validation by name, conversion factors) and
`simp_fill_validation.zip` (simulator check: bias and calibration of each predictor at 10 / 60 / 300 s).*

## Reproducibility

- Notebooks: `research/fill_model/0[1-4]_*.ipynb`, generated from `research/fill_model/_build/`, tested offline
  against a stub of the Lab in the Lab's versions (Python 3.11, pandas 2.0.3, numpy 1.26, scikit-learn 1.5.1).
- The labeller has a self-test on hand-built L3. On a simulated book it matched a brute-force replay exactly
  (queue ahead, fill times, cancels).
- Surfaces are content-addressed (sha256) in SIMP's lake. A run pins the hash in its config, so a replay reads the
  same table.
