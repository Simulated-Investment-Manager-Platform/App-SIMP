import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";

import { FillCallout } from "@/components/OrderHistory";

const fill = {
  fill_id: "F1",
  child_order_id: "C1",
  trader_order_id: "T",
  exec_ts: "2024-01-03T15:00:30Z",
  price: 100.6,
  quantity: 500,
  side: "BUY",
  venue_mic: "XNAS",
  liquidity: "REMOVE",
  market_state: "CONTINUOUS_TRADING",
  fill_model: "T2_REPLAY",
  fees_usd: 1.5,
  commission_usd: 5,
  ref_snapshot: { mid: 100.5, flags: [] },
  cost: {
    fill_no: 1,
    n_fills: 2,
    vs_mid_bps: 9.95,
    vs_arrival_bps: 39.9,
    cost_usd_vs_arrival: 206.5,
    explicit_bps: 1.29,
    fees_usd: 1.5,
    commission_usd: 5,
    benchmarks: { mid: { price: 100.5, bps: 9.95, usd: 50 }, arrival: { price: 100.2, bps: 39.9, usd: 200 } },
    formation: [{ label: "Half-spread paid (crossing)", bps: 4.98 }],
    markouts_bps: { "1m": 49.75 },
    cum_qty: 500,
    cum_order_pct: 0.5,
    cum_leg_pct: 0.5,
  },
};
const data = {
  pm_order: { pm_order_id: "P", side: "BUY", quantity: 1000, reason: "INITIAL", decision_ts: "2024-01-02T21:00:00Z", decision_price: 100, decision_price_source: "close" },
  tca: { ticker: "NVDA" },
  decision: { decision_type: "INITIAL" },
  trader_orders: [{ trader_order_id: "T", strategy: "ALGO_VWAP", broker_id: "BRK_A", status: "EXPIRED", quantity: 1000, start_ts: "2024-01-03T15:00:00Z", end_ts: "2024-01-03T20:50:00Z", arrival_price: 100.2, commission_bps: 1, params: {}, children: [{ child_order_id: "C1", order_type: "LIMIT", venue_mic: "XNAS", status: "FILLED", quantity: 500, sent_ts: "2024-01-03T15:00:00Z", tif: "DAY", fills: [] }] }],
  fills: [fill, { ...fill, fill_id: "F2", cost: { ...fill.cost, fill_no: 2 } }],
};

describe("fill callout", () => {
  it("shows where a fill came from and what it cost", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <FillCallout data={data} index={0} onIndex={() => {}} />
      </QueryClientProvider>,
    );
    expect(screen.getByText(/fill 1 of 2/)).toBeInTheDocument();
    expect(screen.getByText(/Trader order: ALGO_VWAP via BRK_A/)).toBeInTheDocument();
    expect(screen.getByText(/Child order: LIMIT on XNAS/)).toBeInTheDocument();
    expect(screen.getByText("Half-spread paid (crossing)")).toBeInTheDocument();
    expect(screen.getByText("All in, vs arrival")).toBeInTheDocument();
    expect(screen.getByText(/Full order history/)).toBeInTheDocument();
  });
});
