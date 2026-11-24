# Probability of fill: pathway for enhanced TCA

This page sets out how to add **probability of fill** to SIMP: what it means here, what data it
needs and where that data comes from, where ML fits, and the order to build it in. Each phase
gives a usable result on its own, so you can stop after any of them.

## Status (2026-11-19)

| Phase | State | Where |
|---|---|---|
| 0. Scope | Done: the definition below is fixed in code | `simp/execution/fill_prob.py` (module docstring) |
| 1. Baseline | Done, and corrected: BMLL's `FillProbability` turned out to be the naive rate (cancelled orders count as misses), so SIMP now converts it to the rate for an order that stays (×4.1 at L1, about ×6 at L2–5) | `bmll_empirical`; `fill.fp_definition` |
| 2. Structural | Done: `queue` model, calibrated daily to the converted rate | `QueueFillModel` |
| 3. ML | Model v1 trained on the pilot (good ranking, weak on unseen names); v2 ready to train on the full sample; SIMP's `surface` model reads either | notebooks 02–03, `simp data register-fill-surface`, `fill.model = surface` |
| 4. Validate | Notebook ready: never-cancelling probe orders in BMLL's simulator against every prediction | notebook 04, `simp data register-fill-validation` |
| 5. Present | SIMP shows the surface's ship test and the simulator check in the TCA fill panel; results write-up started | [fill-probability-results.md](fill-probability-results.md) |

**To use it:**
1. Pull the fill behaviour ([live-data-setup.md §5b](live-data-setup.md#5b-fill-behaviour-fill-models-optional)).
2. For the Lab-trained model, register notebook 03's and 04's zips:
   `uv run simp data register-fill-surface simp_fill_model.zip` and
   `uv run simp data register-fill-validation simp_fill_validation.zip`.
3. Pick a model under **New run → Execution model → Probability of fill**, or start the **Probability
   of fill** study (S6 in the [run guide](run-guide.md); it adds the surface step once one is registered).
4. Read the *Probability of fill* panel on the TCA page: fill rates, the surface's ship test, and the
   simulator check.

The default, `always`, reproduces every earlier run exactly: same output and config hashes. One
thing changes regardless of the model: LOC orders no longer fill outside their limit (none of the
default desk policy's rules send LOC orders).

---

## 1. Why SIMP needs it: every passive order fills today

In the current engine, every order that rests on the book gets filled:

| Where | What happens today | What it means |
|---|---|---|
| `Executor._t1_continuous` (`simp/execution/models.py`) | Each slice is flagged `ADD` with a 45% coin flip and **always fills in full** at mid ± impact | Passive orders are never missed, so spread capture is overstated and there is no cost for orders that don't fill |
| `Executor._t2` | A slice is `ADD` when the schedule is on track and **always fills**. Only the 10% interval cap can stop it | Same problem: queue position and cancellations play no part |
| `Executor._auction` (LOC) | The LOC child carries `limit`, but **the full quantity fills whatever the auction price** | LOC acts like MOC. An LOC limited below the auction price should not fill |

So fill probability is implicitly 1 throughout. Enhanced TCA needs it in three places:

1. **Simulation (T1/T2):** decide whether each passive child fills and when. Quantity that doesn't
   fill is either cleaned up aggressively (paying the spread plus any drift) or expires (opportunity cost).
2. **Post-trade TCA:** report the passive fill rate, the cost of non-fill, adverse selection on
   filled versus unfilled orders, and predicted versus realised fill rate by venue, broker, price
   level and time of day.
3. **Pre-trade / counterfactual:** the expected cost of resting versus crossing,
   `E[cost_passive] = p·(−h + AS) + (1−p)·(h + drift + impact)`. Here `h` is the half spread and
   `AS` is the adverse-selection markout conditional on a fill. This lets you ask whether the desk
   policy should have worked the order passively.

---

## 2. What exactly to predict

Define it precisely first. The rest of the plan depends on this definition.

> **P(fill | order, market state, τ)**: the probability that a limit order with side *s*, price
> level *L* relative to the touch, size *q*, placed at time *t* on venue *v*, is **filled (fully, or
> by fraction ≥ x) within horizon τ**.

| Choice | Recommendation |
|---|---|
| Fill event | Model the **first fill** and the **complete fill** as separate targets. Partial fills matter for large slices |
| Horizon τ | 10s, 60s, 5m and "to the end of the slice". 60s matches BMLL's metric (below) |
| Price level *L* | In ticks from the same-side touch: −1 = one behind, 0 = join, +1 = improve; plus midpoint peg (dark) |
| Output | Use a **survival curve** S(τ) = P(not filled by τ), not a single number. Any horizon can be read from it |
| Companion quantity | E[markout at +5s/60s **given a fill**]. Without it the simulator makes passive execution look too cheap |

Auction (LOC) fill probability is a separate, simpler problem. An LOC fills if the clearing price is
on the right side of the limit (with a partial fill at the limit price). In historical simulation
the auction price is known, so the fill is decided by a rule and needs no model. A model is only
needed **pre-trade**: P(auction price ≤ limit) from the reference price, imbalance and dislocation
(`AuctionDislocation|ClosingLast` is already pulled).

---

## 3. Data: what is needed and where to get it

### Tier A: BMLL daily and intraday metrics (same API as today, cheap)

These come from `bmll.time_series.query`, the same call `daily_analytics()` in
`backend/connectors/bmll_puller/puller.py` already makes. They are listed in the account's
`lake_staging/bmll/available_metrics.csv`:

| BMLL metric (group) | Freq | Use |
|---|---|---|
| `FillProbability` Bid1…Bid5 / Ask1…Ask5 (*Order fill behavior*) | D | **Direct empirical P(fill within 60s)** for an order placed at book level 1–5. Use it as the baseline and calibration target |
| `MeanRestingTime` Bid/Ask × Filled/Cancelled × level 1–5 | D | Time-to-fill scale; how long orders wait before they are cancelled (censoring) |
| `EBBOOrderPercentage` Filled / Partial / Cancelled | D | Full-fill, partial and never-filled split for orders at the EBBO |
| `EBBOMeanRestingTime` Filled / Partial / Cancelled | D | Same split, measured in time |
| `ExecutedVolume`, `InsertVolume`, `DeleteVolume` Bid/Ask | 1M, 30M | Queue depletion rate (executions plus cancels) by side and time of day. These drive the structural model |
| `LiquidityAroundBBO` | 30M | Depth near the touch, used to estimate the queue ahead |
| `LevelsOrderImbalance`, `LevelsVolumeImbalance` (*Depth liquidity*) | 30M | Book pressure (fills are likelier when the opposite side is heavy) |
| `TradeImbalance` | 30M | Aggressor-side flow |
| `Spread` | 30M | Intraday spread (only the daily value is pulled today) |

**How to get them:** add them to `DAILY_METRICS` / `METRIC_WANTS` in the puller. Suffix names
vary by release, and `resolve_metrics()` already matches them against `time_series.available`. Add
a 30M/1M pull alongside the daily one. Each needs a new lake contract in
`simp/data/lake/contracts.py` and a loader in `simp/data/market.py`, the same pattern as
`spread_bps`.

**Check with BMLL:** the exact `FillProbability` definition. Does it count any fill or only a
complete fill? Is it per order or volume-weighted? Which venues does it cover? Is it measured at
insertion?

### Tier B: Level 3 (order-by-order) data, for ML labels. Data Lab only

BMLL's Level 3 data records every order: insert, modify, cancel, execute, with its price and queue
position. **Every historical limit order is a labelled training example**: its features at insertion,
then either the time it filled or the time it was cancelled (a censored observation). This is the
only source with ground truth for queue position.

- **Where:** inside the BMLL Data Lab (the same environment as T3 / `bmll2.simulation`). Ask BMLL
  which accessor and entitlement your account has for L3 / MBO data per venue.
- **Volume:** L3 data is large, so sample it. A good start is about 50 names, stratified by tick-size
  constraint (price/tick) × ADV, over 20–40 sessions across regimes, including index-rebalance Fridays
  because SIMP trades on them. Use the primary venue first, then XNAS/XNYS/ARCX/BATS.
- **Rights:** the README states that raw BMLL data never leaves. Train in the Lab and export
  **only the model or an aggregated probability surface**. Confirm with BMLL that this export is allowed.

### Tier C: validation sources

| Source | What it validates |
|---|---|
| `bmll2.simulation` (PriceTimeExchange + HistoricalActor), already the T3 path | Puts SIMP's own child orders into the historical book and compares the simulated fills with the model's predictions. The best check available without real executions |
| Real broker child-order data (FIX: new, fill, cancel, with timestamps, limit and venue) | The best check of all, if a client or BMLL can provide it. SIMP has none, because its fills are simulated |

> **Note:** SIMP's own fills are model outputs. They **cannot** validate a fill model. Validation
> has to use L3 or T3 data, or real fills.

---

## 4. Is it ML? Three model levels, swappable behind one interface

You don't need ML to start. BMLL already publishes empirical fill probabilities. ML adds
**conditioning**: queue position, intraday state, order size and event days. Build the levels in
order, so that each one becomes the baseline the next must beat.

### Level 1: empirical lookup (no ML)

`p = FillProbability[listing, date, side, level]` at τ = 60s. Other horizons assume a constant
hazard, `P(τ) = 1 − (1 − P₆₀)^(τ/60)`. Say this assumption whenever the numbers are shown.
Use the day's 30M executed-volume curve to scale by time of day. Dark/midpoint uses venue-level
history as a constant.

### Level 2: structural queue-depletion model (no L3 needed)

An order fills when the volume executed at its price over τ covers the queue ahead of it plus its
own size, or when the far quote moves through its price. As built:

- **Executions** against the order's side are compound Poisson with exponential sizes:
  `V(τ) ~ Gamma(k = λτ / 2s̄, scale = 2s̄)`. λ is `ExecutedVolume|Bid` (for a passive buy) over the
  23,400 s session, shaped through the day by the 30-minute buckets. s̄ is `ExecutedVolume / ExecutedCount`.
- **Queue ahead:** `Q = θ · depth_L`, where depth_L is the shares on the best L levels
  (`TWALiquidityAroundBBO`, time-of-day shaped). θ also absorbs cancellations ahead of the order. An
  explicit cancellation term built from `DeleteVolume` and resting times was dropped: fleeting orders
  dominate those statistics, and they emptied the queue in seconds.
- **Trade-through:** the far quote reaches the order's price, a mid move of one spread plus (L−1)
  ticks. `P_tt = 2Φ(−d / (ψσ√τ))`.
- `p_full = 1 − (1 − P_tt)(1 − P[V ≥ Q + q])`. p_any and E[filled fraction] are closed forms of
  the same Gamma.

**Calibration**, per session × name × side × level, against BMLL's `FillProbability` for an
average inserted order (`InsertVolume / InsertCount`):
1. ψ ≤ 1 scales the volatility so that trade-through explains at most half of BMLL's number. A
   Brownian mid moves more over a minute than real quotes do, and could exceed BMLL's number on
   its own.
2. θ solves `p_full(60 s) = FillProbability` by bisection. After step 1 it always has a solution.

The calibrated model reproduces BMLL exactly at 60 s for a typical order and extrapolates in
size, horizon and time of day. In simulation, the trade-through channel is read off the realised
mid path, so passive fills cluster where the price moved through the order. That adverse selection
shows up as spread capture below the half spread.

### Level 3: ML survival model (L3 labels, trained in the Data Lab)

- **Label:** one row per historical limit order, with `duration` = time to first fill (or full fill)
  and `event` = 1 if filled, 0 if cancelled or still resting at the horizon. Cancellation is
  **censoring**. Training a plain classifier that ignores cancelled orders is biased, because orders
  that get cancelled early are the ones least likely to fill.
- **Model:** start with a **discrete-time hazard model using gradient boosting**. Split time into
  bins (0–1s, 1–5s, 5–15s, 15–60s, 1–5m, …), add one row per order per bin survived, and fit a
  LightGBM binary on "filled in this bin". The product of the hazards gives S(τ). It handles
  censoring correctly, is fast, and is easy to calibrate. Alternatives: XGBoost AFT, Cox / random
  survival forests (`scikit-survival`), and later RNN-based survival on book sequences (see the
  academic work on deep-learning fill probabilities by Maglaras, Moallemi and Wang).
- **Features:**

| Group | Features |
|---|---|
| Order | side, level in ticks from the touch, size / queue at that level, size / average trade size, venue, midpoint versus lit |
| Queue | queue ahead (shares and × average trade size), depth at levels 1–5 on both sides, level imbalance |
| Flow | executed volume and cancel rate at that side over the last 10s, 60s and 5m; trade-sign imbalance; trade count |
| Price | spread in ticks, **tick-constrained flag** (spread = 1 tick), short-horizon volatility, 1–5 min return |
| Time | minutes from the open, minutes to the close, event-day flag (index rebalance, options expiry), auction proximity |
| Name | ADV20, price level, market cap bucket, tick size / price |

- **Validation:** use a **time-ordered split** (train on early months, test on later ones) plus a
  set of held-out names. Report Brier score, log loss, AUC, and a **reliability (calibration) curve
  per level and horizon**; for survival, the C-index and integrated Brier score. **Calibration matters
  more than AUC**, because the simulator draws fills from the probabilities themselves. Apply
  isotonic calibration on a held-out fold. The model must beat Levels 1 and 2 on every metric.

---

## 5. Do you build the model separately? Yes: train offline, serve in SIMP

```
 BMLL Data Lab (L3 lives here)                 SIMP (lake + engine + TCA)
 ┌──────────────────────────────┐              ┌──────────────────────────────────────┐
 │ 1 sample orders from L3      │              │ lake: fill_prob_surface (contract)   │
 │ 2 build features + labels    │   export     │       + bmll fill-behaviour metrics  │
 │ 3 train hazard GBM, calibrate│ ───────────▶ │ simp/execution/fill_prob.py          │
 │ 4 validate (vs L1/L2, T3)    │ surface or   │   FillModel.survival(ctx) -> S(τ)    │
 │ 5 write model card + hash    │ model+hash   │ executor draws fills, seeded RNG     │
 └──────────────────────────────┘              │ TCA: fill rate, non-fill cost, calib │
                                               └──────────────────────────────────────┘
```

**Train/serve parity is the main design constraint.** At simulation time SIMP has no L3 book, only
daily, 30M and 1M aggregates. There are two ways to deal with this:

1. **Export a probability surface (recommended).** In the Lab, evaluate the model over a grid:
   `listing × date × 30-min bucket × side × level × size bucket → S(τ) at fixed τ`. Export it as an
   aggregated derived table. SIMP reads it as a lake dataset with a contract and a manifest hash, so
   it needs no per-order L3 features and no ML runtime in the engine, and the data-rights position
   stays simple.
2. **Export a serving model** trained only on features SIMP can compute (Tier A aggregates + spread
   + vol + time + level + size/ADV), saved as a LightGBM text file or ONNX with a feature spec. This
   is more flexible but adds a dependency and a parity test.

In both cases the run **pins the model/surface hash**, the same way it pins the data snapshot and
desk-policy hashes, so `simp replay` still reproduces the run exactly.

Keep the training code in its own folder, for example `research/fill_model/` (Lab notebooks and
jobs), or as a Lab job spec like `simp lab t3-job`. Keep it **outside** `simp/`, which
stays deterministic and free of the ML stack.

---

## 6. Where it plugs into the code

| Change | File |
|---|---|
| Pull the Tier A metrics (D + 30M/1M) | `backend/connectors/bmll_puller/puller.py` (`DAILY_METRICS`, `METRIC_WANTS`, a new intraday query) |
| Lake contracts: `bmll_fill_behaviour_daily`, `bmll_book_30m`, `fill_prob_surface` | `simp/data/lake/contracts.py` |
| Load into `MarketData` arrays (like `spread_bps`) | `simp/data/market.py` |
| `FillModel` protocol + `AlwaysFill` (current behaviour), `BmllEmpirical`, `QueueDepletion`, `Surface` | new `simp/execution/fill_prob.py` |
| Run config: `cost.fill_model: always \| bmll_empirical \| queue \| surface` (default `always`, so existing runs and replay hashes are unchanged) | `simp/config/run_config.py` |
| T1: choose passive or aggressive per slice, draw the fill from S(τ) with `component_rng(seed, "fill", date)` (a separate RNG stream, so existing draws don't move), clean up unfilled quantity at a later minute at the far touch | `Executor._t1_continuous` |
| T2: draw passive interval fills from S(τ) instead of always filling; unfilled quantity carries forward and goes aggressive when behind | `Executor._t2` |
| LOC: fill only if the auction price is at or inside the limit (deterministic fix, worth doing now) | `Executor._auction` |
| Record `p_fill`, `level`, `queue_ahead_est`, `time_to_fill_s` and `fill_model@hash` in the fill's `ref` | `Executor._fill` callers |
| TCA: passive fill rate, cleanup cost, non-fill opportunity cost, AS \| fill versus unfilled markout, passive-versus-aggressive counterfactual | `simp/analytics/tca.py` |
| Study `fill_model`: the same run under `always` / `bmll_empirical` / `queue` / `surface` | `simp study` (like `cost_params`) |
| UI: a "Fill probability" tab in TCA with a reliability chart and fill rate by venue / broker / level / time of day | `frontend` |
| Tests: monotonicity (P falls with queue ahead and with a level further behind; rises with τ), `always` reproduces the golden hashes, seeded determinism | `backend/tests` |

---

## 7. Pathway and order of work

| Phase | Work | Data | Output | Effort |
|---|---|---|---|---|
| **0. Scope** | Fix the definition (§2), the horizons and the TCA outputs. Confirm entitlements with BMLL: `FillProbability`, 1M/30M order stats, L3, Lab compute, export rights | none | One-page spec | 1–2 days |
| **1. Baseline** | Pull Tier A; `FillModel` interface with `always` + `bmll_empirical`; LOC limit fix; fill-rate and non-fill-cost TCA; `fill_model` study | Tier A | First enhanced-TCA view: "passive fill rate X%, non-fill cost Y bps" | ~1 week |
| **2. Structural** | Queue-depletion model calibrated to BMLL's 60s `FillProbability`; responds to size and time of day | Tier A (1M/30M) | `queue` model; calibration plot against BMLL | 1–2 weeks |
| **3. ML** | Lab pipeline: sample L3, label with censoring, hazard GBM, calibrate, validate against L1/L2; export surface + model card | Tier B | `surface` model, pinned by hash | 2–4 weeks |
| **4. Validate** | T3: replay SIMP child orders in `bmll2.simulation` and compare against predicted S(τ); real broker fills if any become available | Tier C | Validation report | 1–2 weeks |
| **5. Present** | UI tab, run-guide section, BMLL demo: "how much of the passive saving survives once fills are uncertain" | none | Demo + docs | ~1 week |

**Key milestone after Phase 1:** compare R3 (T1 with flows) under `always` and under
`bmll_empirical`. The difference is the passive-execution saving the current engine assumes but
cannot justify. It is a clear, defensible enhanced-TCA result before any ML.

---

## 8. Pitfalls to avoid

- **Ignoring censoring.** Cancelled orders are not failed fills. Use survival labels.
- **Ignoring adverse selection.** Fills come when the price moves against you, so model
  E[markout | fill] alongside P(fill). Otherwise passive execution looks too cheap.
- **Tick-constrained versus small-tick names.** They behave very differently: in large-tick names,
  queue position decides almost everything. Stratify both the sample and the validation by this.
- **Event days.** Index-rebalance Fridays have abnormal flow, and SIMP trades on exactly those days.
  Include them in training or flag them.
- **Look-ahead.** Features must use data from before insertion only. The engine already has a
  look-ahead guard; keep the fill model behind it.
- **Treating SIMP's own fills as truth.** They are simulated. Validate against L3, T3 or real fills.
- **Determinism.** Use a separate seeded RNG stream, and pin the model hash, so `simp replay` still
  matches exactly.
