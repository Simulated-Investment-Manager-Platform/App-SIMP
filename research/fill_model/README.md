# Fill model research (Phases 3–4)

Notebooks that run **inside the BMLL Data Lab** and package results for SIMP. They use the Lab's own data
access (`bmll2`), never the Data API (`bmll.data.*`). See [docs/fill-probability-data.md](../../docs/fill-probability-data.md), Route A.

| Notebook | What it does | Brings back |
|---|---|---|
| `01_data_lab_discovery.ipynb` | Lab environment, the `bmll2` data-access and simulator API (signatures and docstrings), a one-ticker L3 probe, BMLL example notebooks | `simp_lab_discovery.zip` (no market data unless `SAVE_SAMPLES = True`) |
| `02_label_postings_from_l3.ipynb` (v2: parallel, per-day aggregates, relabels v1 files, BMLL `size_ahead`, half-hour flow) | For every limit order posted in continuous trading on each ticker-day of the plan: features at posting (side, size, level, queue ahead, spread, touch sizes, last-minute executions and mid move) and outcome (first / full fill, filled share at 1/10/60/300 s; cancel, modify and the close are censoring). Keeps the order-level table in the Lab | `simp_fill_l3.zip`: fill-probability surface (Kaplan–Meier, cells of ≥ 5 orders), levels 1–5 check against BMLL's `FillProbability`, schema, run log, simulator example sources |
| `03_train_fill_model.ipynb` (v2) | Phase 3: discrete-time hazard model on scale-free inputs SIMP can supply (the name's own naive fill rate, queue in minutes of flow, size relative to the mean order, half-hour flow, spread, level, side, time), 6 out-of-name folds, ship test against the lookup table and corrected Phase 1, conversion factors re-measured. v1 (pilot) was (scikit-learn gradient boosting per time bin, monotone in queue ahead, level and flow) on notebook 02's postings; out-of-time and leave-one-ticker-out validation against Kaplan–Meier calibration and a lookup-table baseline; our queue ahead vs BMLL's `size_ahead`; optional check of BMLL's `FillProbability` definition | `simp_fill_model.zip`: `fill_surface_v1.parquet` (P(full / any fill by 1/10/60/300 s) on a grid SIMP can look up), `model_card.json`, validation and calibration tables |
| `04_simulator_validation.ipynb` | Phase 4: BMLL's simulator replays the real book (`HistoricalActor` → `PriceTimeMatchingEngine`) while a probe strategy posts never-cancelling passive orders at levels 1–3; their simulated fills at 10 / 60 / 300 s against Kaplan–Meier, naive (BMLL), corrected Phase 1 and the surfaces | `simp_fill_validation.zip`: summary (ECE, bias, Brier by predictor and horizon), calibration, by name and level, per-probe table |

**Lab facts (from notebook 01, 2026-11-19):** bmll2 2026.9.23.2, Python 3.11, pandas 2.0.3, numpy 1.26,
scikit-learn 1.5 (no LightGBM / XGBoost); 32 CPUs, 260 GB RAM, 513 GB disk. L3 for one stock-day:
`NormalisedSecurity.from_bigi(bigi, date).market_data(feed="L3").incremental_book_L3()`, with the BIGI from
`ticker_references(mic)`. Venue tables via `get_market_data(market, date, table_name)` use lower-case names
(`l3`, `trades-plus`, ...).

`_build/` holds the scripts that generate the notebooks (`python3 _build/build_02_label.py 02_label_postings_from_l3.ipynb`);
notebook 03 reuses notebook 02's labeller and L3-access cells by tag, so both always run the same code.

**Pilot results (notebook 02, 8 names × 4 days, 2026-11-19)**
- 77–97% of posted orders are cancelled or modified within 60 s (fast-cancelling flow); Nasdaq replaces change the
  order id on almost every UPDATE (about 2.1M a day for AAPL), which ends the posting, correctly: priority is lost.
- So the naive 60 s fill rate (cancels counted as misses) is 5–21% at the touch, while Kaplan–Meier P(full fill within
  60 s if the order stays) is 17–71% (AZO, MTD low; JPM, MSFT, COST high). SIMP's orders stay, so the latter applies.
- Fill probability rises with horizon (AZO: 9% / 25% / 52% at 10 / 60 / 300 s), falls steeply with queue ahead (AAPL:
  25% with nothing ahead, 0.7% with 2k–10k shares ahead) and with book level, and is U-shaped through the day (54% at
  the open, about 43% midday, 65% into the close). Orders of 100 shares or fewer fill less often than 100–500-share ones,
  probably because fast cancels carry information, which is why Phase 4 checks with orders that never cancel.

**Tested here** before it goes to the Lab: notebook 02's labeller has a built-in self-test on hand-built L3 rows, and
on a simulated price-time book its queue-ahead, fill times and cancels matched a brute-force replay exactly. Notebooks 02
and 03 run end to end against a stub `bmll2` in a Lab-matching environment (Python 3.11, pandas 2.0.3, numpy 1.26,
scikit-learn 1.5.1).

**Pilot results (notebook 03 v1, 2026-11-19)**
- BMLL's `FillProbability` is the naive rate: our naive complete-fill rate matched it with mean absolute error 0.016
  over 320 cells (correlation 0.93); the stays rate was 0.20 away. Stays / BMLL by level: 4.1, 6.4, 6.2, 6.1, 5.6,
  now SIMP's Phase 1 conversion (`STAY_UPLIFT`).
- Queue ahead equals BMLL's `size_ahead` exactly at level 1; deeper, BMLL also counts the better levels (the measure
  v2 uses).
- Model v1 ranked well (C-index 0.78–0.91) but was poorly calibrated for held-out names (ECE 0.01–0.26), hence v2.
