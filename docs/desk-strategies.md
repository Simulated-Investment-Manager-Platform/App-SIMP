# Desk strategies: what the desk can choose

The PM decides what to trade, how much and by when. The desk policy (a YAML rules table, picked in
step 5 of the New run wizard and edited in Settings) decides how each PM order is traded. This page
lists every strategy a policy leg can name, what the simulator does with it, and the parameters it
reads. The code is `simp/execution/models.py` and `simp/execution/risk_bid.py`; the checks on
parameters are in `simp/desk/policy.py`.

## The menu

| Strategy | Where it trades | What the simulator does | Leg `params` |
|---|---|---|---|
| `MOC` | Closing auction | Auction price + auction impact on the day's same-side MOC/LOC quantity | — |
| `LOC` | Closing auction | As MOC, but fills only if the auction price (with impact) is at or inside the limit; otherwise the order expires unfilled | `limit_bps`, `limit_ref` (`arrival` or `prior_close`), or an absolute `limit` |
| `ALGO_VWAP` | Continuous | Slices follow the intraday volume curve over the leg window | (`pov_cap` is not read; see below) |
| `ALGO_TWAP` | Continuous | Slices evenly spaced in time; each slice's impact is scaled by √(its participation ÷ the order's average), so it pays more than VWAP where volume is thin | — |
| `ALGO_POV` | Continuous | Trades `pov_rate` of the day's continuous volume from the window start; finishes early when done, or leaves the rest unfilled at the window end | `pov_rate` (0.005–0.5, default 0.10) |
| `ALGO_IS` | Continuous | Front-loaded volume-curve schedule; half spread + square-root impact | — |
| `HIGH_TOUCH` | Continuous | Volume-curve schedule; half spread + square-root impact | — |
| `PORTFOLIO_TRADE` | Close | Whole order at the close, zero impact, the broker's portfolio fee (2 bps at BRK_C) | — |
| `RISK_BID` | Close, off-exchange (venue `OTC`) | A broker takes the day's program as principal at the close; the desk is quoted one premium before the close, charged as commission | see [Risk bid](#risk-bid) |
| `INTERNAL_CROSS` | Close | Netting of opposite flow (`flows.netting`), not chosen in a policy | — |

`PORTFOLIO_TRADE` has no price for the risk the broker takes, so a policy that widens it makes
trading look free. Use `RISK_BID` for that comparison.

## How each execution model treats them

* **T0** fills every strategy at the CRSP close with zero cost; strategies make no difference.
* **T1** uses the schedules above with the square-root impact law, which is order-level: a
  VWAP over 13:00–15:50 is charged the same impact as one over the full day. The POV rate
  therefore changes when an order finishes and whether it completes, not its impact. TWAP is the
  exception, through its per-slice factor.
* **T2** replays the schedules against real Trades Plus minute volume. TWAP's even target falls
  behind in thin minutes (each minute is capped at `t2_interval_cap`, 10%) and catches up by
  crossing the spread; POV's rate replaces that cap, so it takes `pov_rate` of every minute's volume.
* With a fill model (`fill.model` other than `always`), TWAP and POV slices go through the same
  passive-posting logic as VWAP slices.

## LOC limits

A policy can't hold one absolute price for every stock, so LOC legs carry a relative limit:

```yaml
- {strategy: LOC, broker: BRK_B, params: {limit_bps: 100, limit_ref: arrival}}
```

For a buy the limit is `ref × (1 + limit_bps / 10,000)`; for a sell, `ref × (1 − limit_bps / 10,000)`.
`arrival` is the price when the order is entered (15:45 by default for close legs); `prior_close`
is the previous session's close in today's share units. The engine stores the absolute limit on the
trader order (`params.limit`) and on the child order. An LOC that misses expires: for an index fund
that shows up as opportunity cost in the TCA, because there is no continuous trading after the close.

## Risk bid

Every `RISK_BID` leg at one broker on one day forms one program (one `program` row). The desk
prices it from data up to the prior close, the way a broker quotes a bid in the afternoon:

| Term | Formula |
|---|---|
| Unwind days | T = q ÷ (`unwind_pov` × ADV20), capped at 20 sessions |
| Unwind impact | `impact_mult` × Y σ √(q ÷ ADV20), in bps (the T1 participation law) |
| Holding risk | r = notional × σ × √(T ÷ 3) (USD standard deviation of a linear unwind) |
| Program risk | √((1 − `rho`) Σ r² + `rho` (Σ side × r)²) |
| Premium | `base_bps` + notional-weighted impact + `risk_aversion` × program risk ÷ notional, capped at `max_bps` |

Because sells carry the opposite sign, a balanced program (sell the deletion, buy the addition) is
quoted tighter than a one-sided one. `rho = 0` models a broker that hedges the market with futures.
The fill is the CRSP close for the whole quantity, with no exchange fees; the premium is the
commission, so the TCA reports it as explicit cost. The quote and its pieces are stored on each
trader order (`params.risk_bid`) and on the program's `fee_bps`.

Parameters and defaults (`base_bps` 2, `impact_mult` 0.8, `unwind_pov` 0.10, `risk_aversion` 0.5,
`rho` 0.3, `max_bps` 100) are placeholders that give quotes of a few to a few tens of bps on liquid
large caps. On the synthetic test world they quote 6–17 bps. Calibrate them to real bids before
presenting results. The program is priced with its first leg's params, so keep them identical across
rules that send to the same broker.

## Brokers

By default (`broker_quality: uniform`) every broker executes alike and brokers differ only in
commission (BRK_A 1.5 bps, BRK_B 1.0, BRK_C 0 + a 2 bps portfolio fee, BRK_D 3.0, BRK_E 1.0). That
is how every earlier run worked, and it remains the default so old configs replay unchanged. With
`broker_quality: profiles` (step 5 of the wizard; the PM-book presets use it), each broker also
scales how its orders execute (`BROKER_QUALITY` in `backend/simp/desk/reference.py`):

| Broker | Impact, small orders | Impact, ≥ 1% ADV | Spread paid | Auction impact | Passive share | Dark routing | The trade-off |
|---|---|---|---|---|---|---|---|
| BRK_A algorithmic | 0.85 | 0.95 | 0.90 | 1.00 | 55% | 1.2× | best on small orders, mid commission |
| BRK_B close specialist | 1.20 | 1.25 | 1.00 | 0.85 | 40% | 0.8× | good in the auction, weak intraday |
| BRK_C portfolio trading | 1.10 | 1.15 | 1.00 | 1.00 | 45% | 1.0× | for programs, not single names |
| BRK_D high touch | 1.15 | 0.70 | 0.80 | 1.00 | 50% | 1.8× | expensive on small orders, finds blocks for large ones |
| BRK_E algorithmic, low cost | 1.10 | 1.30 | 1.10 | 1.00 | 35% | 0.8× | cheapest commission, most impact |

Where each factor acts:
* **Impact** scales T1's square-root impact term, in plain and fill-model runs. T2 has no impact
  term, so the impact factors don't act there.
* **Spread paid** scales the half spread a crossing slice pays: IS and high touch in T1, cleanup
  crosses with a fill model, and aggressive T2 slices.
* **Auction impact** scales MOC and LOC impact.
* **Passive share** replaces the 45% default (or `fill.passive_share`).
* **Dark routing** scales the name's dark-pool share when slices are routed.

Each fill's `ref_snapshot` records the broker factors it used.

**These numbers are placeholders.** They give the desk real choices, but they are not calibrated.
Replace them with figures from real broker TCA (or the [TCA regression](tca-regression.md)) before
comparing brokers in a presentation.

**Broker comparisons are noisy.** In the synthetic test world, the default policy splits VWAP orders
70/30 between BRK_A and BRK_E at random. Even with `uniform` brokers, where execution is identical,
BRK_E's orders measured 21.4 bps of execution cost against BRK_A's 14.7 over 6.5 months. That gap
is market noise, because arrival-to-fill cost is dominated by price moves. The profiles moved the
two by the intended 1–1.5 bps. To compare brokers, use many orders, compare like with like (size,
time of day), or compare the modelled `impact_bps` on fills rather than raw slippage.

## Bundled policies

| Policy | What it changes against `default` |
|---|---|
| `default` | MOC when the order fits 5% of the expected auction, else MOC 5% + VWAP 13:00–15:50 |
| `algo_menu` | Corporate-action exits by TWAP over the day; orders that fit the auction by LOC at 100 bps through arrival; large orders MOC 5% + POV at 8% from 13:00; large arrival orders POV at 15% |
| `risk_bid` | Index adds and deletes to a risk bid at BRK_C; large rebalance orders MOC 5% + risk bid for the rest |

To compare them, make the headline run (R3 in the [run guide](run-guide.md)) once per policy and
change only step 5. The run's config hash includes the policy, so each is a separate,
reproducible run.

New policy files are copied into the database when the API starts, and so is the `OTC` venue that
risk-bid fills use. Restart the API, or run `simp db upgrade`, before submitting a run with
`risk_bid`; otherwise the fills fail the venue foreign key.

## Not modelled yet

* `pov_cap` on VWAP legs (in `default.yaml`) is still not read. Honouring it would change the
  results of existing default-policy runs.
* Trading over several days, pre-positioning before an index event, tolerance bands, futures
  overlays and block or conditional orders.
* The index fund's PM sends every order as `TARGET_CLOSE`. PM books ([PM books](pm-books.md)) send
  `ARRIVAL`, `VWAP_DAY` or `TARGET_CLOSE` with an urgency and an alpha half-life, which a policy can
  route on (`urgency`, `max_half_life_days`, `book`; see the `pm_books` policy).
