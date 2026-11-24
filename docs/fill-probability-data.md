# Fill probability: getting the Tier B and Tier C data

This is your part of Phases 3 and 4. **You get the data and the answers from BMLL. The developer
writes the labelling, training and validation code.** Phases 0–2 (the BMLL daily and 30-minute
metrics, the empirical and queue models) need nothing from this page. They use the normal
`puller.py` pull.

## Route A (use this): everything inside the BMLL Data Lab

The Data API route below (Route B) is blocked while the account's `apiv2` quota is used up. It
also leaves the open question of whether L3 may leave the Lab at all. So the work runs **inside
the Data Lab** with its own data access (`bmll2`), and only packaged results come back here.

| Step | You do (in the Lab) | Hand back | Unblocks |
|---|---|---|---|
| L1 | Upload [`research/fill_model/01_data_lab_discovery.ipynb`](../research/fill_model/01_data_lab_discovery.ipynb), **Run All**, download `simp_lab_discovery.zip` | the zip | Notebook 02 |
| L2 | Upload [`02_label_postings_from_l3.ipynb`](../research/fill_model/02_label_postings_from_l3.ipynb) and [`fill_l3_plan.csv`](../research/fill_model/fill_l3_plan.csv) (56 names, 1,144 ticker-days: the 48-name stratified plan plus the pilot) to the same Lab folder, **Run All** (8 workers, about 1–3 h), download `simp_fill_l3.zip` | per-ticker-day surface and BMLL check, schema, run log | notebooks 03 and 04 (they read the labelled postings left in the Lab) |
| L3 | Upload [`03_train_fill_model.ipynb`](../research/fill_model/03_train_fill_model.ipynb) (v2), **Run All** (30–90 min), download `simp_fill_model.zip` | surface v2, model card with the ship test, validation by name, re-measured conversion factors | `uv run simp data register-fill-surface simp_fill_model.zip` |
| L4 | Upload [`04_simulator_validation.ipynb`](../research/fill_model/04_simulator_validation.ipynb), **Run All**, download `simp_fill_validation.zip` | simulated fills of never-cancelling probes vs every prediction | `uv run simp data register-fill-validation simp_fill_validation.zip` |

L1 and the L2 pilot are done (2026-11-19; findings in [research/fill_model/README.md](../research/fill_model/README.md)).
The Lab serves L3 per stock-day through `bmll2`, and the simulator and its examples are
installed. Notebook 02 keeps the order-level table in the Lab and brings back only aggregated cells of at least five
orders, unless you set `EXPORT_POSTINGS = True`.

Notebook 01 makes no Data API calls and downloads no market data. It records:
- the Lab environment: CPUs, memory, disk, installed packages;
- every public `bmll2` function and class, with signatures and docstrings, which is how the Lab
  documents itself;
- which functions load L3 and trades, and with which parameters;
- the `bmll2.simulation` classes;
- a one-ticker L3 probe, run only if the loader can filter by ticker, and saving column types and
  event codes but no rows unless `SAVE_SAMPLES = True`;
- any BMLL example notebooks it finds in the Lab.

If some steps show FAIL, send the zip anyway: `errors.log` says why, and that is enough to write notebook 02.

Questions for BMLL are then only the ones the Lab can't answer, mainly rights (what may leave the Lab)
and possibly compute limits. Hold the email until L1 is back.

## Route B: the Data API from your machine (blocked by quota for now)

The order below matters. Each step's output decides how the next step is done.

| Step | You do | Hand back | Unblocks |
|---|---|---|---|
| B1 | Run `l3_tools.py discover` | the `_discovery/` folder (no market data in it) | The L3 labeller code |
| B2 | Ask BMLL the questions in [§3](#3-questions-for-bmll) | their answers, pasted into a file | Data rights, definitions, Lab plan |
| B3 | Build and estimate the pilot plan | `fill_l3_plan_estimate.csv` | Go/no-go on size |
| B4 | Pull the pilot (8 names × 4 days) | `lake_staging/bmll_l3/` | Phase 3 pipeline, end to end |
| B5 | Pull the full sample (48 names × 24 days) | the same folder, larger | Phase 3 training |
| C1 | Confirm Data Lab and `bmll2.simulation` access, and get an example | the example notebook/docs | Phase 4 T3 validation job |
| C2 | Run the T3 validation job the developer writes, in the Lab | its output Parquet | Real calibration chart |
| C3 | (Optional) real broker child-order fills | an anonymised FIX-style CSV | Ground-truth validation |

---

## 1. Tier B: Level 3 (order-by-order) data

### What it is and why it is needed

L3 records every order event on a venue's book: insert, modify, cancel and execute, with the order
ID, side, price and size. Every historical limit order is a labelled example. Its features are what
the book looked like when it was inserted. Its outcome is when it filled, or when it was cancelled
(a *censored* example). This is the only source of ground truth for queue position.

Your SDK (bmll 1.25.6, in `backend/connectors/bmll_puller`) can query it directly through the Data
API: `bmll.data.query("l3", MIC=..., Ticker=..., start_date=...)`. `bmll.data.list_tables()` lists
`l3` ("L3 Data Equity", timestamp field `TimestampNanoseconds`), along with `l2`, `cbbo` and
`trades_plus`. Whether **your account** is entitled to US L3, and whether you may keep it outside
the Lab, is what B1 and B2 establish.

### B1. Discovery (about 5 minutes, no market data downloaded except 200 sample rows)

```bash
cd backend/connectors/bmll_puller
```

```bash
uv run python l3_tools.py discover --out ../../lake_staging/bmll_l3/_discovery
```

It uses the same login as `puller.py` (`BMLL_KEY_PATH`, `BMLL_USERNAME`, plus `BMLL_LAB_ORG_ID`
if you have an organisation account). It writes:

| File | What the developer reads from it |
|---|---|
| `list_tables.csv` | whether `l3` / `l2` / `cbbo` are visible to you, and their required filters |
| `describe_l3.csv` (and l2, cbbo, trades_plus, trades) | field names and types: order ID, event type, side, price, size, remaining size, timestamps, any queue-position field |
| `inventory_us.csv` | from which date each US venue has L3 (`L3Equity`) |
| `known_issues_us.csv` | days to exclude (packet loss, outages) |
| `l3_estimates.csv` | rows and GB for one ticker-day on 4 names, which sets the sample size |
| `l3_sample_200_rows.csv` | 200 rows of AAPL L3 at 15:00 on 2026-03-20, to see the event codes |
| `summary.json` | all of the above in one place, plus any errors |

**Send the whole `_discovery/` folder.** If `l3` isn't in `list_tables.csv`, stop and go to B2: the
account needs the L3 entitlement, or the work moves into the Data Lab.

> `l3_sample_200_rows.csv` is a small extract of vendor data. If your licence forbids sharing even
> that, delete it before sending. `describe_l3.csv` and `summary.json` (field names and event codes)
> are enough.

### B3. Sample plan and size estimate

The sample is stratified, not "everything", because L3 for one liquid name-day can be hundreds of
MB.

- **Names: 48**, from the S&P 500 names SIMP trades, in 4 strata of 12:
  tick-constrained (median spread ≤ 1.2 ticks) or not, × ADV above or below the median. Add the
  names with the largest index-rebalance orders, since SIMP's TCA cares most about those.
- **Days: 24** in Jul 2025 – Jun 2026: 2 ordinary sessions per month, plus the 4 quarterly rebalance
  Fridays (third Friday of Mar/Jun/Sep/Dec), plus 2 high-volatility days. Leave out days in
  `known_issues_us.csv`.
- **Venue:** each name's primary listing (XNYS or XNAS) first. ARCX, BATS and EDGX come later, only
  if the venue effect turns out to matter.
- **Pilot first:** 8 names × 4 days (2 per stratum, one of them a rebalance Friday).

Generate both plans from your live snapshot with the SIMP CLI (it reads spreads, prices, ADV and
the fund's orders from the lake):

```bash
cd backend
```

```bash
uv run simp lab fill-sample-plan --names 8 --days 4 --out fill_l3_pilot.csv
```

```bash
uv run simp lab fill-sample-plan --names 48 --days 24 --out fill_l3_plan.csv
```

Then size them without downloading anything:

```bash
cd connectors/bmll_puller
```

```bash
uv run python l3_tools.py estimate --plan ../../fill_l3_pilot.csv
```

Send `fill_l3_pilot_estimate.csv`. As a rule of thumb, the pilot should be a few GB. If the full
plan is above roughly 150 GB, cut to fewer days per name rather than fewer names. Once the schema
is known, the developer will also give you a `columns=` list to shrink the pull.

### B4 / B5. Pull

```bash
uv run python l3_tools.py pull --plan ../../fill_l3_pilot.csv --out ../../lake_staging/bmll_l3 --max-gb 20
```

Files land at `lake_staging/bmll_l3/MIC=XNAS/date=2026-03-20/AAPL.parquet`. An interrupted pull
resumes and skips finished files. Don't edit or merge the files. The developer's labeller reads
them as they are and records their hashes. Run the full plan the same way once the pilot works end
to end, with `--max-gb` set to the estimate.

**If BMLL says L3 must stay in the Data Lab** (see B2), don't pull. Tell the developer, and you'll
get a Lab job instead. It runs the same labeller inside the Lab and exports only an aggregated
probability surface (listing × date × 30-min bucket × side × level × size bucket → probability).

---

## 2. Tier C: validation data

### C1. The BMLL simulator (T3) in the Data Lab

SIMP's fills are simulated, so they can't validate a fill model. The next best thing is BMLL's
simulator (`bmll2.simulation`: `PriceTimeExchange` + `HistoricalActor`). It replays the historical
L3 book and lets a test order sit in the queue. Its fills are the closest available stand-in for
real ones. `bmll2` exists **only inside the Data Lab**, not in the SDK you have locally.

Ask BMLL for (also in §3):

1. Confirmation that your organisation has Data Lab and `bmll2.simulation`, and which version.
2. **A minimal working example** (a notebook is ideal): one passive limit order placed at the best
   bid at a given time, replayed with `HistoricalActor` against one ticker-day, then the agent's
   fills read back (time, quantity, price). This is the piece the developer needs.
3. How to run it as a job (`bmll.compute.create_job`), where job output is written (an S3 URI or
   Lab storage path), and the compute limits.

What happens next: SIMP will export a run's passive child orders
(`simp lab fill-orders RUN_ID`, built in Phase 4). The developer writes a Lab job that replays each
one in the simulator. You upload the CSV, run the job and download its output Parquet. SIMP then
imports it, and the TCA calibration chart compares predicted fill probabilities with simulator
fills rather than with SIMP's own draws.

### C3. Real executions (optional, best evidence there is)

Any real child-order data: your own, a BMLL client sample, or an academic dataset. It can be
anonymised (hashed account and order IDs). Fields needed per child order event:

| Field | FIX tag (typical) |
|---|---|
| child order ID, parent order ID | 11 ClOrdID, parent ref |
| symbol / ISIN, side | 55, 54 |
| order type, limit price, quantity, time in force | 40, 44, 38, 59 |
| venue | 100 ExDestination / 30 LastMkt |
| event type (new, partial fill, fill, cancel, replace) and its timestamp (ms or better) | 150 ExecType, 60 TransactTime |
| fill quantity and price, cumulative and leaves quantity | 32, 31, 14, 151 |
| liquidity flag (added / removed / auction) | 851 LastLiquidityInd |

CSV or Parquet, one row per event. Even a few thousand passive child orders would give a real
calibration check.

---

## 3. Questions for BMLL

Copy these into an email or a ticket, then paste the answers into
`lake_staging/bmll_l3/bmll_answers.md`.

**Definitions (needed for Phases 1–2 as well)**

1. `FillProbability|Bid1…Ask5` (daily): is a "fill" any execution or a complete fill? Is it per
   order (a count share) or volume-weighted? Which orders are included: all inserts at that level,
   visible orders only, orders cancelled within milliseconds? Is the 60s clock started at insertion?
   Is it measured only in continuous trading?
2. `TWALiquidityAroundBBO|Bid1LevelsShares` / `LiquidityAroundBBO` (30M): is `BidNLevelsShares` the
   **cumulative** shares on the best N levels, or the shares at level N only?
3. `MeanRestingTime|BidCancelledN` / `BidFilledN`: is the level the one at insertion?
4. Output format of `bmll.time_series.query(..., frequency="30M")`: what is the timestamp column
   called, and is it the bucket start or end? Which timezone?

**Level 3**

5. Is our account entitled to US equity L3 through the Data API (`bmll.data.query("l3", ...)`)? For
   which venues (XNYS, XNAS, ARCX, BATS, EDGX, IEXG, MEMX), and from which dates?
6. Does L3 flag hidden or reserve (iceberg) orders, odd lots, and modifications that keep or lose
   queue priority? Are there documented event-type codes?
7. Typical size of one liquid US name-day of L3, and any per-query or monthly volume limits on our
   account.

**Rights**

8. May L3 extracts be stored and processed **outside** the Data Lab (on our own machine), or only
   inside it?
9. May we export and show **derived** results: a trained model, an aggregated fill-probability
   table by listing/date/time bucket, and charts? These would go to BMLL colleagues and in a demo.

**Data Lab / simulator (Tier C)**

10. Do we have Data Lab access and `bmll2.simulation`? Which version?
11. A minimal example of a passive limit order in `PriceTimeExchange` with `HistoricalActor`, and of
    reading its fills (see C1).
12. How to submit it as a job with `bmll.compute.create_job`, where outputs go, and the compute
    limits.

---

## 4. What you'll get back, and when

| You hand back | The developer builds |
|---|---|
| `_discovery/` + answers 1–4 | Corrections to the Phase 1–2 metric definitions if BMLL's differ from the assumptions in `simp/execution/fill_prob.py` |
| `_discovery/` + answers 5–9 | An L3 labeller (order lifecycle → features + censored outcome) that runs locally or as a Lab job |
| pilot L3 | A first end-to-end Phase 3 run: labels, hazard-GBM, calibration report against Levels 1/2 |
| full sample L3 | The Phase 3 model and its exported surface, loaded by SIMP as `fill.model = surface` |
| answers 10–12 + example | The Phase 4 T3 validation job and `simp lab fill-orders` / import |
| T3 job output | The validation report and the real calibration chart in the TCA "Fill probability" tab |
