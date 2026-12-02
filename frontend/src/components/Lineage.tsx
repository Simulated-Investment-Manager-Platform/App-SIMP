"use client";

import { ExternalLink } from "lucide-react";
import Link from "next/link";
import * as React from "react";

import { Timeline } from "@/components/aceternity";
import { IntradayChart } from "@/components/charts";
import { type Col, DataTable } from "@/components/DataTable";
import { FillCallout, fillCostColumns, useLineage } from "@/components/OrderHistory";
import { CostEstimatesCard, OrderDetailCards, useCostEstimates } from "@/components/OrderParts";
import { Card, CardHeader, Drawer, ErrorBox, Skeleton, Status } from "@/components/ui";
import { clock, dt, num, px } from "@/lib/format";

export { CostEstimatesCard, OrderDetailCards, useCostEstimates } from "@/components/OrderParts";

const KIND_TONE: Record<string, string> = { decision: "bg-[#6250d6]", trader: "bg-accent", fill: "bg-good", close: "bg-ink-3" };

export function LineageDrawer({ pmOrderId, onClose }: { pmOrderId: string | null; onClose: () => void }) {
  const q = useLineage(pmOrderId);
  const d = q.data;
  const { cm, e, estimates, range, toPx } = useCostEstimates(pmOrderId, d);
  const [pick, setPick] = React.useState<number | null>(null);
  React.useEffect(() => setPick(null), [pmOrderId]);
  const fillIndex = React.useMemo(() => new Map(((d?.fills ?? []) as any[]).map((f, i) => [f.fill_id, i])), [d]);
  const pm = d?.pm_order;
  const t = d?.tca;
  return (
    <Drawer
      open={!!pmOrderId}
      onOpenChange={(v) => !v && onClose()}
      title={pm ? `${t?.ticker ?? pm.permno} · ${pm.side} ${num(pm.quantity)} sh · ${pm.reason}` : "Order lineage"}
      subtitle={pmOrderId ? `PM order ${pmOrderId} · decision → trader orders → child orders → fills → close` : undefined}
    >
      {q.isLoading && <Skeleton className="h-96" />}
      {q.error && <ErrorBox error={q.error} />}
      {d && (
        <div className="space-y-5">
          <div className="-mb-2 flex flex-wrap items-center justify-between gap-2 text-xs text-ink-3">
            <span>Click any fill (chart, timeline or table) for its history and cost.</span>
            <Link href={`/orders/${pmOrderId}`} className="inline-flex items-center gap-1 font-medium text-accent hover:underline">
              Full order history <ExternalLink className="h-3 w-3" />
            </Link>
          </div>
          <div className="grid gap-4 lg:grid-cols-[1fr_320px]">
            <Card>
              <CardHeader
                title="Intraday price, execution date"
                subtitle={
                  d.chart?.synthetic_intraday
                    ? "Synthetic minute path rebuilt from lake columns · execution-date share basis"
                    : d.chart?.bars_source
                      ? `Minute mid from Trades Plus (${d.chart.bars_source}) · execution-date share basis`
                      : "Day VWAP only (no tick data pulled)"
                }
              />
              <div className="p-2">
                {d.chart ? (
                  <IntradayChart chart={d.chart} fills={d.fills} decision={d.chart.decision_price_exec_basis} arrival={d.chart.arrival_price} estimates={estimates} range={range} onFillClick={setPick} />
                ) : (
                  <div className="p-6 text-xs text-ink-3">No intraday data for this date.</div>
                )}
              </div>
            </Card>
            <Card className="p-4">
              <h4 className="mb-3 text-xs font-semibold uppercase tracking-wide text-ink-2">Timeline</h4>
              <div className="max-h-[300px] overflow-y-auto pr-1">
                <Timeline
                  items={(d.timeline as any[]).slice(0, 40).map((ev, i) => ({
                    key: `${ev.kind}${i}`,
                    time: dt(ev.ts),
                    title:
                      ev.kind === "fill" && fillIndex.has(ev.fill_id) ? (
                        <button className="text-left hover:text-accent hover:underline" onClick={() => setPick(fillIndex.get(ev.fill_id)!)}>
                          {ev.label}
                        </button>
                      ) : (
                        <span>{ev.label}</span>
                      ),
                    body: ev.price ? `${px(ev.price)}${ev.quantity ? ` · ${num(ev.quantity)} sh` : ""}` : undefined,
                    tone: KIND_TONE[ev.kind],
                  }))}
                />
              </div>
            </Card>
          </div>

          <CostEstimatesCard data={e} loading={cm.isLoading} toPx={toPx} />

          <OrderDetailCards d={d} />

          {(d.trader_orders as any[]).map((to) => (
            <Card key={to.trader_order_id}>
              <CardHeader
                title={
                  <span className="flex flex-wrap items-center gap-2">
                    {to.strategy} via {to.broker_id} <Status value={to.status} />
                  </span>
                }
                subtitle={`${to.trader_order_id} · ${num(to.quantity)} sh · ${clock(to.start_ts)}–${clock(to.end_ts)} ET · arrival ${px(to.arrival_price)} · ${to.commission_bps} bps commission · rule ${to.params?.rule ?? "—"}`}
              />
              <DataTable
                data={(to.children as any[]).flatMap((c) => (c.fills.length ? c.fills.map((f: any) => ({ ...f, child: c })) : [{ child: c }]))}
                height={260}
                rowKey={(r: any, i) => r.fill_id ?? `${r.child.child_order_id}${i}`}
                onRowClick={(r: any) => r.fill_id && fillIndex.has(r.fill_id) && setPick(fillIndex.get(r.fill_id)!)}
                columns={[...fillColumns, ...fillCostColumns]}
              />
            </Card>
          ))}
        </div>
      )}
      <FillCallout data={d} index={pick} onIndex={setPick} />
    </Drawer>
  );
}

const fillColumns: Col<any>[] = [
  { header: "Child", accessorFn: (r) => r.child.child_order_id.slice(-8), cell: (c) => <span className="font-mono">{c.getValue() as string}</span> },
  { header: "Venue", accessorFn: (r) => r.child.venue_mic },
  { header: "Type", accessorFn: (r) => r.child.order_type },
  { header: "Sent (ET)", accessorFn: (r) => clock(r.child.sent_ts) },
  { header: "Exec (ET)", accessorFn: (r) => clock(r.exec_ts) },
  { header: "Qty (sh)", accessorFn: (r) => r.quantity, cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Price", accessorFn: (r) => r.price, cell: (c) => px(c.getValue()), meta: { num: true } },
  { header: "Liq.", accessorKey: "liquidity" },
  { header: "State", accessorKey: "market_state" },
  { header: "Fees ($)", accessorFn: (r) => r.fees_usd, cell: (c) => num(c.getValue(), 2), meta: { num: true } },
  { header: "Comm. ($)", accessorFn: (r) => r.commission_usd, cell: (c) => num(c.getValue(), 2), meta: { num: true } },
  { header: "Mid at exec", accessorFn: (r) => r.ref_snapshot?.mid, cell: (c) => px(c.getValue()), meta: { num: true } },
  { header: "Model", accessorKey: "fill_model" },
];
