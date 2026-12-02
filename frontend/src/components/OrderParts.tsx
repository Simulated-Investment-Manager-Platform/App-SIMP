"use client";

/** Pieces of one order's view shared by the lineage drawer and the order page. */

import { useQuery } from "@tanstack/react-query";

import { type CostEstimate } from "@/components/charts";
import { type Col, DataTable } from "@/components/DataTable";
import { Badge, Card, CardHeader, CostCell, KV, Side, Skeleton, Status } from "@/components/ui";
import { getJson } from "@/lib/api/client";
import { bps, dt, num, pct, px, usd } from "@/lib/format";

/** Every cost model's estimate for one order, as chart lines: each model's implied average fill price. */
export function useCostEstimates(pmOrderId: string | null, d: any) {
  const cm = useQuery({ queryKey: ["order-cost-models", pmOrderId], enabled: !!pmOrderId, queryFn: () => getJson<any>(`/orders/${pmOrderId}/cost-models`) });
  const e = cm.data;
  // each model's implied average fill price, from the chart's own arrival line so the lines sit on its scale
  const arrivalPx: number | undefined = d?.chart?.arrival_price ?? e?.arrival_price;
  const sgn = e?.side === "SELL" ? -1 : 1;
  const toPx = (b: number | null | undefined) => (arrivalPx && b !== null && b !== undefined ? arrivalPx * (1 + (sgn * b) / 1e4) : null);
  const shown = new Set([e?.best_lab_model, e?.closest_model, "simp_t1"].filter(Boolean));
  const estimates: CostEstimate[] = e?.available
    ? (e.models as any[])
        .filter((m) => m.role === "estimate" && m.predicted_bps !== null)
        .map((m) => ({ name: m.name, price: toPx(m.predicted_bps)!, shown: shown.has(m.name) }))
        .filter((m) => m.price !== null)
    : [];
  const q10 = e?.models?.find((m: any) => m.name === "hgb_q10")?.predicted_bps;
  const q90 = e?.models?.find((m: any) => m.name === "hgb_q90")?.predicted_bps;
  const range = toPx(q10) !== null && toPx(q90) !== null ? { lo: Math.min(toPx(q10)!, toPx(q90)!), hi: Math.max(toPx(q10)!, toPx(q90)!) } : null;
  return { cm, e, estimates, range, toPx };
}

/** PM order, implementation shortfall, liquidity & reference, the three-way repricing and the program. */
export function OrderDetailCards({ d }: { d: any }) {
  const pm = d.pm_order;
  const t = d.tca;
  return (
    <>
      <div className="grid gap-4 md:grid-cols-3">
        <Card className="p-4">
          <h4 className="mb-2 text-xs font-semibold uppercase tracking-wide text-ink-2">PM order</h4>
          <KV
            items={[
              ["Side", <Side key="s" side={pm.side} />],
              ["Quantity", `${num(pm.quantity)} (decision basis)`],
              ["Filled", num(pm.filled_qty)],
              ["Split factor", pm.quantity_adjustment_factor],
              ["Instruction", pm.instruction],
              ["Decision", dt(pm.decision_ts)],
              ["Decision price", `${px(pm.decision_price)} (${pm.decision_price_source})`],
              ["Deadline", dt(pm.deadline_ts)],
              ["Status", <Status key="st" value={pm.status} />],
              ["Decision type", d.decision?.decision_type],
              ["Created by", pm.created_by],
            ]}
          />
        </Card>
        <Card className="p-4">
          <h4 className="mb-2 text-xs font-semibold uppercase tracking-wide text-ink-2">Implementation shortfall (bps)</h4>
          {t ? (
            <KV
              items={[
                ["Delay", <CostCell key="a" v={t.delay_bps} max={100} />],
                ["Execution", <CostCell key="b" v={t.execution_bps} />],
                ["Explicit", <CostCell key="c" v={t.explicit_bps} />],
                ["Opportunity", <CostCell key="d" v={t.opportunity_bps} />],
                ["Total IS", <CostCell key="e" v={t.is_bps} max={100} />],
                ["Exec cost (excl. delay)", <CostCell key="f" v={t.exec_cost_bps} />],
                ["vs benchmark", <CostCell key="g" v={t.slip_benchmark_bps} />],
                ["Cost $", usd(t.cost_usd)],
              ]}
            />
          ) : (
            <div className="text-xs text-ink-3">No TCA row (order cancelled before execution).</div>
          )}
        </Card>
        <Card className="p-4">
          <h4 className="mb-2 text-xs font-semibold uppercase tracking-wide text-ink-2">Liquidity & reference</h4>
          {t && (
            <KV
              items={[
                ["Q / ADV20", pct(t.pct_adv, 3)],
                ["Q / auction vol", pct(t.pct_auction, 3)],
                ["Q / expected auction", pct(t.pct_exp_auction, 3)],
                ["Spread", `${bps(t.spread_bps)} bps`],
                ["Intraday vol", pct(t.vol_intraday)],
                ["Imbalance", t.imbalance_side ? `${t.imbalance_side} ${usd(t.imbalance_notional)}` : "—"],
                ["Arrival / avg / close", `${px(t.arrival_price)} / ${px(t.avg_price)} / ${px(t.close_price)}`],
                ["Markouts 1s/5s/60s/300s", [t.markout_1s, t.markout_5s, t.markout_60s, t.markout_300s].map((x: number) => bps(x)).join(" / ")],
                ["Next open vs close", `${bps(t.next_open_vs_close_bps)} bps`],
                ["Flags", (t.flags ?? []).join(", ") || "none"],
              ]}
            />
          )}
        </Card>
      </div>

      {d.reprice && (
        <Card className="p-4">
          <h4 className="mb-2 text-xs font-semibold uppercase tracking-wide text-ink-2">Repriced three ways (+ T0 and handoff), cost vs decision, bps</h4>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
            {[["T0 close", "t0"], ["MOC", "moc"], ["VWAP", "vwap"], ["Arrival", "arrival"], ["Handoff (Tue close)", "handoff"]].map(([l, k]) => (
              <div key={k} className="rounded-md border border-line p-2">
                <div className="text-[10px] uppercase text-ink-3">{l}</div>
                <div className="num text-sm">{px(d.reprice[`${k}_price`])}</div>
                <CostCell v={d.reprice[`${k}_bps`]} max={100} />
              </div>
            ))}
          </div>
        </Card>
      )}

      {d.program && (
        <div className="text-xs text-ink-2">
          <Badge>{(d.trader_orders as any[]).some((t) => t.strategy === "RISK_BID") ? "RISK_BID" : "PORTFOLIO_TRADE"}</Badge> program {d.program.program_id} via {d.program.broker_id}: {d.program.n_orders} orders, {usd(d.program.notional)}, fee {d.program.fee_bps} bps, closing-price guarantee.
        </div>
      )}
    </>
  );
}

/** Every cost model's estimate for this order (docs/tca-regression.md), against what it realised. */
export function CostEstimatesCard({ data, loading, toPx }: { data: any; loading: boolean; toPx: (b: number | null | undefined) => number | null }) {
  if (loading) return <Skeleton className="h-24" />;
  if (!data) return null;
  if (!data.available) {
    return (
      <Card className="p-4">
        <h4 className="mb-1 text-xs font-semibold uppercase tracking-wide text-ink-2">Pre-trade cost estimates</h4>
        <div className="text-xs text-ink-3">{data.reason}</div>
      </Card>
    );
  }
  const est = (data.models as any[]).filter((m) => m.role === "estimate");
  const rows = est
    .filter((m) => m.predicted_bps !== null)
    .sort((a, b) => Math.abs(a.error_vwap_bps ?? 1e9) - Math.abs(b.error_vwap_bps ?? 1e9));
  const missing = est.length - rows.length;
  const cols: Col<any>[] = [
    {
      header: "Model",
      accessorKey: "name",
      cell: (c) => (
        <span className="flex items-center gap-1.5">
          <span className="font-medium">{c.getValue() as string}</span>
          {c.getValue() === data.closest_model && <Badge tone="good">closest here</Badge>}
          {c.getValue() === data.best_lab_model && <Badge tone="neutral">best in Lab</Badge>}
          {c.getValue() === "simp_t1" && <Badge tone="neutral">SIMP today</Badge>}
        </span>
      ),
    },
    { header: "Estimate (bps)", accessorKey: "predicted_bps", cell: (c) => <span className="num">{bps(c.getValue(), 2)}</span>, meta: { num: true } },
    { header: "Implied avg price", accessorFn: (r) => toPx(r.predicted_bps), cell: (c) => <span className="num">{px(c.getValue())}</span>, meta: { num: true } },
    { header: "Off by, vs VWAP (bps)", accessorKey: "error_vwap_bps", cell: (c) => <CostCell v={c.getValue() as number} max={20} />, meta: { num: true } },
    { header: "Off by, vs arrival (bps)", accessorKey: "error_arrival_bps", cell: (c) => <span className="num text-ink-3">{bps(c.getValue(), 1)}</span>, meta: { num: true } },
    { header: "Lab error (bps)", accessorKey: "lab_mae_bps", cell: (c) => <span className="num text-ink-3">{num(c.getValue(), 2)}</span>, meta: { num: true } },
    { header: "Inputs", accessorKey: "needs_history", cell: (c) => <span className="text-[11px] text-ink-3">{c.getValue() ? "30-min history" : "daily"}</span> },
  ];
  const r = data.realised ?? {};
  return (
    <Card>
      <CardHeader
        title="Pre-trade cost estimates"
        subtitle={`Each model's expected cost for this order (dotted lines on the chart; toggle them in its legend) · realised ${bps(r.vwap_bps, 1)} bps vs interval VWAP, ${bps(r.arrival_bps, 1)} bps vs arrival${missing ? ` · ${missing} models need the 30-minute history (from 2026-03-16): no estimate for this date` : ""}`}
        right={data.run_best_model ? <Badge tone="neutral">closest over the run: {data.run_best_model}</Badge> : undefined}
      />
      <DataTable data={rows} height="auto" className="rounded-none border-x-0 border-b-0" columns={cols} rowKey={(x: any) => x.name} />
    </Card>
  );
}
