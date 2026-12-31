# PM books: active portfolios against the S&P 500

A PM book is a portfolio manager's view of what to own, turned into PM orders the desk executes.
The index fund is one kind of book. This page covers the others: rule-based signal PMs, any model
portfolio you supply, a real manager's 13F holdings, and several books running on one desk. Each
book is measured against the S&P 500 and against its own costless paper portfolio, so you can see
how much of the PM's idea survives trading.

Code: `backend/simp/strategies/books/` (the books), `backend/simp/analytics/books.py` (reports),
`backend/simp/data/thirteenf.py` (13F import). The universe is S&P 500 members, mapped to BMLL.

## Running one

In the New run wizard pick a preset, or choose the fund **Active PM book** (one book) or
**Multi-PM platform** (several books) and edit the books as JSON in step 1.

| Preset | Book |
|---|---|
| `active_momentum` | 12-1 month momentum, tilted from S&P weights at 300 bps ex-ante tracking error, long-only |
| `active_reversal_ls` | 1-week reversal, long the top and short the bottom quintile, 100/100 market neutral, equal weight |
| `active_low_vol` | low trailing volatility, top quintile, long-only |
| `active_130_30` | momentum 130/30 |
| `index_via_books` | the S&P 500 index fund through the book framework (the known-answer check) |
| `multi_pm_platform` | index 40%, momentum 25%, reversal long-short 15%, low vol 20% on one desk |
| `multi_pm_sector_neutral` | sector-neutral stock pickers: index core 35%, reversal 130/30 15%, 52-week high 20%, momentum 130/30 15%, low beta 15%, on the `pm_books` desk ([below](#sector-neutral-stock-pickers)) |

From the CLI the same presets work with `simp run --preset active_momentum` (and any config file).

## What a book is

Each entry in `books` is a `BookConfig` (`backend/simp/config/run_config.py`):

| Field | Meaning |
|---|---|
| `book_id` | name of the book (capitals, digits, `_`) |
| `source` | `index` (S&P cap weights on the index calendar), `file` (a model-portfolio CSV), `signal` |
| `signal` | `reversal`, `momentum`, `low_vol`, `high_52w` or `low_beta` (signal books) |
| `sector_neutral` | signal books: rank within each sector and hold the S&P's sector weights (default false) |
| `construction` | `tilt`, `top` or `long_short` (signal books) |
| `weighting` | `cap` or `equal` for `top` and `long_short` legs |
| `quantile` | share of the universe in each leg (default 0.2) |
| `gross_long`, `gross_short` | leg sizes as a share of NAV: 1.0/1.0 market neutral, 1.3/0.3 a 130/30 |
| `te_target_bps` | `tilt`: ex-ante tracking error against the S&P (default 300) |
| `max_weight` | position cap (default 5%) |
| `lookback_sessions`, `skip_sessions`, `rebalance_sessions` | signal window and how often the book rebalances |
| `no_trade_band_bps` | skip weight changes smaller than this (exits always trade) |
| `max_turnover` | cap on one-way turnover per rebalance, as a share of NAV |
| `min_ticket_usd` | drop trades smaller than this |
| `instruction`, `urgency`, `alpha_half_life_days` | what the PM tells the desk (defaults below) |
| `exec_lag_sessions` | sessions from decision (at a close) to execution (default 1) |
| `borrow_bps` | annual stock-borrow fee on short positions (default 30) |
| `aum_share` | multi-book runs: the book's share of the fund (they sum to 1) |
| `file`, `renormalize` | file books: the CSV, and whether to rescale after dropping names outside the universe |

**Book types.** Any signed weights work. `tilt` is long-only and fully invested. `top` holds the
top quantile long, at `gross_long` (below 1 keeps cash). `long_short` holds both legs. File books
hold whatever the file says, longs and shorts. Net exposure (long minus short) must not exceed 1,
because the fund cannot borrow cash. Shorts pay `borrow_bps` a year on their market value, charged
daily and shown separately. Margin and hard-to-borrow names are not modelled.

## Sources

**Signals** read CRSP returns up to the decision close only (a test changes every later return and
checks the weights do not move):

| Signal | Definition | Default rebalance | Instruction | Urgency | Half-life |
|---|---|---|---|---|---|
| `reversal` | minus the last 5 sessions' total return | weekly | `ARRIVAL` | `HIGH` | 3 days |
| `momentum` | total return from 252 to 21 sessions ago | monthly | `VWAP_DAY` | `MEDIUM` | 60 days |
| `low_vol` | minus the volatility of the last 252 daily returns | quarterly | `TARGET_CLOSE` | `LOW` | 250 days |
| `high_52w` | total-return level over its highest level in the last 252 sessions (1.0 at a new high) | monthly | `VWAP_DAY` | `MEDIUM` | 90 days |
| `low_beta` | minus the beta to the cap-weighted S&P over the last 252 sessions (betting against beta) | quarterly | `TARGET_CLOSE` | `LOW` | 250 days |

At the start of a run there is less history than the lookback. The signal uses what there is
(at least 20 returns) and the book is flagged `SHORT_HISTORY`. `tilt` sets its tilt strength by
bisection, so the ex-ante tracking error (a one-factor model on a year of trailing returns) meets
`te_target_bps`.

**File books** read a CSV with columns `available_from` (or `date`), `permno` or `ticker`, and
`weight` (a signed share of NAV). The rows for one date are the whole portfolio from that date on.
The book trades at the close of the first session on or after it, executing `exec_lag_sessions`
later. Relative paths are looked up under `<lake>/books/`. The file is pinned by sha256 when the
run is submitted, and the engine refuses a file that has changed since.

**Index books** use the index fund's calendar and cap weights unchanged. With no band, cap or
ticket, `index_via_books` reproduces `index_replication` exactly: same NAV every day, same fills,
same output hash. A test checks this.

## 13F books: a real manager's holdings

```bash
export SIMP_SEC_USER_AGENT="Your Name your-contact"
```

```bash
uv run simp data pull-13f --cik 1067983 --name berkshire --start 2022-01-01
```

The command lists the manager's 13F-HR filings on SEC EDGAR and reads each information table. It
drops options and principal amounts, maps CUSIPs to CRSP permnos with the lake's
`stksecurityinfohist` (the 9-character CUSIP valid at the report date first), and writes
`<lake>/books/berkshire_13f.csv` plus a `.coverage.json` listing mapped holdings and value share
per filing. Each holding becomes available on its **filing date**, not the quarter end, so the
book never knows a position before it was public. Amendments and notices are skipped and counted.
SEC asks automated clients to name themselves, so the command will not run without
`SIMP_SEC_USER_AGENT`. `--from-dir` reads filings saved earlier instead.

Use the output as a book: `{"book_id": "BRK", "source": "file", "file": "berkshire_13f.csv"}`.
The book keeps the S&P 500 members and rescales them to full weight, so it is "the S&P 500 part
of this manager's book".

What 13F cannot tell you: when inside the quarter the manager traded, their shorts, non-US
holdings or cash. A 13F book measures what it costs our desk to hold that book, not what the
manager paid.

## What the PM tells the desk

Every PM order from a book carries its `instruction`, `urgency` and `alpha_half_life_days`
(table above; set them on the book to override). Corporate-action exits and investor flows keep the
index fund's handling. The desk policy can route on them with three `when` conditions:

```yaml
when: {urgency: [HIGH]}             # LOW / MEDIUM / HIGH
when: {max_half_life_days: 5}       # the idea decays at least this fast
when: {book: [REV, MOM]}            # by PM
```

The `pm_books` desk policy is an example:
- Ideas with a half-life of 5 days or less go to implementation shortfall early in the day, or POV at 15% if large.
- Medium-urgency VWAP orders go to VWAP.
- Low-urgency orders go to the close.
- Index books keep the index close rules.

## Several books on one desk

`multi_book` runs two or more books in one fund. Each book has its own positions, cash, NAV and
share of investor flows, and sizes its trades from its own holdings. The engine keeps the fund
ledger and checks every session that the books add up to it: shares exactly, NAV to the cent.

Sharing the desk is where the books affect each other:
- Opposite orders in the same name on the same day cross internally at the close (netting).
- Same-side orders in one closing auction add to each other's auction impact.
- The fund's cash check scales every book's buys together.

Costs belong to the book whose order paid them. The report shows each book's share of traded
notional that crossed with another book.

## Sector-neutral stock pickers

The `multi_pm_platform` books tilt on market-wide signals, so much of their active return is sector
bets: momentum piles into whichever sector ran, low vol into utilities and staples. A pod-style
platform asks each PM for stock selection only. `sector_neutral: true` does that for any signal
book (`construct.py`, `build_sector_neutral`):

* z-scores are taken inside each sector, not across the universe;
* each sector is sized to its S&P weight B_s in the book's universe: `tilt` renormalises the sector
  to B_s (the tilt strength is still set for `te_target_bps`), `top` holds gross_long × B_s,
  `long_short` gross_long × B_s long and gross_short × B_s short;
* so the book's net sector weights equal the index's at every rebalance (up to `max_weight`), and
  the Brinson allocation effect should be close to zero, with what is left being drift between
  rebalances. Each build reports `sector_gap_bps`, the largest sector deviation.

A sector with fewer than 3 scored names holds its benchmark weights (flag `SECTOR_NO_SIGNAL`).
Sectors are the latest CRSP SIC code per name, not point-in-time.

The `multi_pm_sector_neutral` preset puts five books on the `pm_books` desk:

| Book | Share | Signal and construction | Horizon and desk handling |
|---|---|---|---|
| `CORE` | 35% | S&P 500 index | quarterly, at the close |
| `REV_SN` | 15% | 1-week reversal, 130/30, equal weight, 5 bp band | weekly, `HIGH`, 3-day half-life → IS or POV |
| `H52_SN` | 20% | 52-week high, tilt at 250 bps TE | monthly, `MEDIUM` → VWAP |
| `MOM_SN` | 15% | 12-1 momentum, 130/30 | monthly, `MEDIUM` → VWAP |
| `BAB_SN` | 15% | low beta, top quintile, 50% turnover cap | quarterly, `LOW` → close |

What it is built to show:
* **Selection versus allocation.** Compare each pod's attribution with the same signal in
  `multi_pm_platform`. Allocation should shrink towards zero here.
* **Crossing between PMs who disagree.** Reversal buys last week's losers and momentum buys last
  year's winners, inside the same sectors, so many of their orders are opposite. The books report
  shows the share of each book's notional that crossed internally.
* **Horizon mix on one desk.** Orders range from a 3-day half-life to 250 days, so the `pm_books`
  routing spreads them over IS, POV, VWAP and the close.

```bash
uv run simp run --preset multi_pm_sector_neutral
```

To make your own, copy the books into the wizard (fund **Multi-PM platform**), change the shares
(they must sum to 1) or swap signals. `sector_neutral` works with any signal and construction.

## Reports

The run page shows a **PM books** panel. `GET /api/runs/{run_id}/books` returns the same reports
plus daily rows from the `book_daily` table. Index runs report the fund as one book, `FUND`.

* **Performance against the S&P 500**:
  - annualised return and the benchmark's
  - active return, tracking error, information ratio (annualised mean active return ÷ tracking error)
  - beta, volatility, maximum drawdown
  - average gross and net exposure
  - turnover, fees, borrow and explicit costs per year
* **Paper portfolio.** The run is repeated with every PM order filled in full at its decision price,
  with no costs (`Engine(paper=True)`). The same strategy runs on the paper holdings, so a trade the
  real desk missed is not counted twice. The **gap** (paper minus actual return, bps a year) is the
  cost of turning decisions into positions. The order-level TCA splits it into:
  - **delay**: decision to arrival
  - **execution**: arrival to fill, which is impact and spread
  - **explicit**: fees and commission
  - **missed trades**: opportunity cost of unfilled quantity
  - **other**: compounding, cash scaling, and names the paper held that the book never bought

  Set `paper: false` in the config to skip the paper run.
* **Sector attribution.** Brinson-Fachler, daily, summed over the window, against S&P cap weights.
  Allocation is (w_p − w_b)(r_b,s − R_b) and selection is C_p,s − w_p r_b,s per sector, plus cash.
  Together they equal the holdings-based active return. The rest of the NAV-based active return is
  intraday trading, costs, fees and borrow. Sectors come from CRSP SIC codes
  (`backend/simp/data/sectors.py`, an approximation of GICS).
* **Desk mix**: the share of each book's traded notional by desk strategy.

An illustration from the synthetic test world (6.5 months, no real alpha in the returns, so read
it for magnitudes only). The multi-PM platform on the default desk gave a paper gap per year of:

| Book | Gap |
|---|---|
| index | 11 bps |
| low vol | 51 bps |
| reversal long-short | about 2,000 bps (turning over 81× a year; execution alone was 1,700 bps) |

The reversal book's idea did not survive its own trading.

### One book's page

**PM books** on the run page (or the link in the panel) opens `/runs/{run_id}/books`, one book at a
time. `GET /api/runs/{run_id}/books/{book_id}?top=25` serves it.

* **Decisions on the chart.** The book's cumulative return, its paper portfolio and the S&P 500.
  Each trading day has a marker: ▲ when the book bought more than it sold, ▼ when it sold more,
  sized by notional traded. Hovering shows the day's largest buys and sells. Clicking opens the day:
  its P&L and the largest `top` orders on each side (decision price, average fill, fill rate, IS,
  desk strategy). Each order links to its full chain, and the blotter link filters to that book and
  day. The blotter and `/api/runs/{run_id}/orders` take a `book` filter.
* **P&L split.** Each book keeps an average-cost basis per name, so every day:

  net P&L = realised + Δ unrealised + income − trading costs − fees − borrow = NAV change − flows

  Realised P&L is booked when a position shrinks, closes or flips, or when a name is delisted or
  cash is paid in lieu of a fractional share. Income is dividends net of payments on shorts. The
  columns are `realised_pnl_usd`, `unrealised_pnl_usd` and `income_usd` on `book_daily`. Runs
  made before them show net P&L, costs and decisions only.
* **Implementation shortfall in dollars**, per day from the book's orders: delay and execution
  against the decision price, explicit costs, and the missed-trade cost. Delay and execution are
  already inside realised and unrealised P&L through the fill prices, so the shortfall is shown
  beside the P&L, not subtracted from it.
* **Exposure**: long and short market value and cash, and the day-by-day table.

## Setting up an existing installation

* `uv run simp db upgrade` adds the PM-order columns and the `book_daily` table (migration
  `f2b7c4d8e1a6`). Restart the API so the new funds and the `pm_books` desk policy are seeded.
  Migration `a9d3c6e1f4b2` adds the realised, unrealised and income columns to `book_daily`.
* Sector attribution needs SIC codes. Snapshots pulled before this change have none, and every
  name shows as Unclassified, so re-pull CRSP (`simp data pull --source live --crsp-only`) to get
  `siccd` on `stksecurityinfohist`.

## Limits

* The universe is S&P 500 members only; names outside it are dropped from file and 13F books.
* No margin model, borrow availability or short rebate; no leverage beyond net exposure 1.
* Signal books are research vehicles for execution, not alpha claims. Check for overfitting before
  reading anything into their returns.
* Each book in a multi-book run pays borrow on its own shorts, scaled down where another book's
  long nets the fund's position.
