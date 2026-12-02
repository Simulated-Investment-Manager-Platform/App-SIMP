"use client";

/**
 * One order's execution history: the fill callout (any fill's path and cost) and the full order page.
 * Both read GET /api/orders/{pm_order_id}/lineage: each fill carries `cost` (simp/analytics/order_history.py),
 * and the response carries `execution` (ordered vs executed, legs, venue and liquidity mix, shortfall in $).
 */

import * as DialogP from "@radix-ui/react-dialog";
import { useQuery } from "@tanstack/react-query";
import { ArrowLeft, ChevronLeft, ChevronRight, ExternalLink, X } from "lucide-react";
import Link from "next/link";
import * as React from "react";

import { Timeline } from "@/components/aceternity";
import { ExecutionProgress, IntradayChart, ShortfallBars } from "@/components/charts";
import { type Col, DataTable } from "@/components/DataTable";
import { CostEstimatesCard, OrderDetailCards, useCostEstimates } from "@/components/OrderParts";
import { Badge, Card, CardHeader, CostCell, ErrorBox, KV, Side, Skeleton, Stat, Status } from "@/components/ui";
import { getJson } from "@/lib/api/client";
import { bps, clock, dt, num, pct, px, usd } from "@/lib/format";

export const useLineage = (pmOrderId: string | null) =>
  useQuery({ queryKey: ["lineage", pmOrderId], enabled: !!pmOrderId, queryFn: () => getJson<any>(`/orders/${pmOrderId}/lineage`) });

const BENCH_LABEL: Record<string, string> = {
  mid: "Mid at the fill",
  arrival: "Arrival (trader order)",
  decision: "Decision price",
  interval_vwap: "Interval VWAP",
  day_vwap: "Day VWAP",
  close: "Close",
};

const KIND_TONE: Record<string, string> = { decision: "bg-[#6250d6]", trader: "bg-accent", fill: "bg-good", close: "bg-ink-3" };

/* ------------------------------------------------------------------------------------------- per-fill columns */
/** Extra columns for any fills table: what the fill cost. Rows are fills (or `{ child }` rows without one). */
export const fillCostColumns: Col<any>[] = [
  { header: "vs mid (bps)", accessorFn: (r) => r.cost?.vs_mid_bps, cell: (c) => <CostCell v={c.getValue() as number} max={20} />, meta: { num: true } },
  { header: "vs arrival (bps)", accessorFn: (r) => r.cost?.vs_arrival_bps, cell: (c) => <CostCell v={c.getValue() as number} max={50} />, meta: { num: true } },
  { header: "Cost vs arrival ($)", accessorFn: (r) => r.cost?.cost_usd_vs_arrival, cell: (c) => <span className="num">{num(c.getValue(), 0)}</span>, meta: { num: true } },
];

/* -------------------------------------------------------------------------------------------- the fill callout */
/** A fill's history and cost: where it came from (decision → trader order → child order → fill), what it cost
 *  against each benchmark, how its price was formed, and what the price did after. ← / → step through fills. */
export function FillCallout({ data, index, onIndex, orderPage = true }: { data: any; index: number | null; onIndex: (i: number | null) => void; orderPage?: boolean }) {
  const fills: any[] = data?.fills ?? [];
  const f = index !== null ? fills[index] : null;
  const n = fills.length;
  React.useEffect(() => {
    if (index === null) return;
    const on = (e: KeyboardEvent) => {
      if (e.key === "ArrowRight" && index < n - 1) onIndex(index + 1);
      if (e.key === "ArrowLeft" && index > 0) onIndex(index - 1);
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [index, n, onIndex]);
  const trader = f ? (data.trader_orders as any[]).find((t) => t.trader_order_id === f.trader_order_id) : null;
  const child = trader ? (trader.children as any[]).find((c) => c.child_order_id === f.child_order_id) : null;
  const pm = data?.pm_order;
  const c = f?.cost ?? {};
  const ref = f?.ref_snapshot ?? {};
  const ticker = data?.tca?.ticker ?? pm?.permno;
  return (
    <DialogP.Root open={!!f} onOpenChange={(v) => !v && onIndex(null)}>
      <DialogP.Portal>
        <DialogP.Overlay className="fixed inset-0 z-[60] bg-black/40" />
        <DialogP.Content className="fixed left-1/2 top-1/2 z-[61] flex max-h-[90vh] w-[min(760px,calc(100vw-32px))] -translate-x-1/2 -translate-y-1/2 flex-col rounded-xl border border-line bg-page shadow-2xl focus:outline-none">
          {f && (
            <>
              <div className="flex items-start justify-between gap-3 border-b border-line px-5 py-3.5">
                <div className="min-w-0">
                  <DialogP.Title className="text-base font-semibold text-ink">
                    {ticker} · fill {num(c.fill_no)} of {num(n)} · {f.side} {num(f.quantity)} sh @ {px(f.price)}
                  </DialogP.Title>
                  <DialogP.Description className="mt-0.5 text-xs text-ink-3">
                    {dt(f.exec_ts)} · {f.venue_mic} · {f.liquidity} · {f.market_state} · {f.fill_model} · fill {f.fill_id}
                  </DialogP.Description>
                </div>
                <div className="flex shrink-0 items-center gap-1">
                  <button className="rounded p-1 text-ink-3 hover:bg-line/50 hover:text-ink disabled:opacity-30" disabled={index === 0} onClick={() => onIndex((index ?? 0) - 1)} aria-label="Previous fill">
                    <ChevronLeft className="h-4 w-4" />
                  </button>
                  <button className="rounded p-1 text-ink-3 hover:bg-line/50 hover:text-ink disabled:opacity-30" disabled={index === n - 1} onClick={() => onIndex((index ?? 0) + 1)} aria-label="Next fill">
                    <ChevronRight className="h-4 w-4" />
                  </button>
                  <DialogP.Close className="rounded p-1 text-ink-3 hover:bg-line/50 hover:text-ink" aria-label="Close">
                    <X className="h-4 w-4" />
                  </DialogP.Close>
                </div>
              </div>
              <div className="space-y-4 overflow-y-auto px-5 py-4">
                <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                  <Mini label="vs mid at fill" v={<CostCell v={c.vs_mid_bps} max={20} />} sub="bps" />
                  <Mini label="vs arrival" v={<CostCell v={c.vs_arrival_bps} max={50} />} sub={`bps · ${usd(c.cost_usd_vs_arrival)} incl. fees`} />
                  <Mini label="Fees + commission" v={<span className="num text-sm">${num((c.fees_usd ?? 0) + (c.commission_usd ?? 0), 2)}</span>} sub={`${bps(c.explicit_bps, 2)} bps`} />
                  <Mini label="Order done after it" v={<span className="num text-sm">{pct(c.cum_order_pct, 1)}</span>} sub={`${num(c.cum_qty)} sh · leg ${pct(c.cum_leg_pct, 1)}`} />
                </div>

                <Section title="Where this fill came from">
                  <Timeline
                    items={[
                      { key: "d", time: dt(pm.decision_ts), title: <span>{data.decision?.decision_type ?? pm.reason} decision · {pm.side} {num(pm.quantity)} sh</span>, body: `decision price ${px(pm.decision_price)} (${pm.decision_price_source})`, tone: KIND_TONE.decision },
                      trader && {
                        key: "t",
                        time: dt(trader.start_ts),
                        title: <span>Trader order: {trader.strategy} via {trader.broker_id} <Status value={trader.status} /></span>,
                        body: `${num(trader.quantity)} sh · window ${clock(trader.start_ts)}–${clock(trader.end_ts)} ET · arrival ${px(trader.arrival_price)} · ${trader.commission_bps} bps commission${trader.params?.rule ? ` · rule ${trader.params.rule}` : ""}${trader.params?.limit ? ` · limit ${px(trader.params.limit)}` : ""}${trader.params?.pov_rate ? ` · POV ${pct(trader.params.pov_rate, 0)}` : ""}`,
                        tone: KIND_TONE.trader,
                      },
                      child && {
                        key: "c",
                        time: dt(child.sent_ts),
                        title: <span>Child order: {child.order_type} on {child.venue_mic} <Status value={child.status} /></span>,
                        body: `${num(child.quantity)} sh · ${child.tif}${child.limit_price ? ` · limit ${px(child.limit_price)}` : ""}${child.fill_estimate?.model ? ` · fill model ${child.fill_estimate.model}` : ""}`,
                        tone: "bg-accent/60",
                      },
                      {
                        key: "f",
                        time: dt(f.exec_ts),
                        title: <span>Fill: {num(f.quantity)} sh @ {px(f.price)} · {f.liquidity}</span>,
                        body: `${c.seconds_after_sent !== null && c.seconds_after_sent !== undefined ? `${num(c.seconds_after_sent, 1)} s after the child order was sent` : ""}${c.participation ? ` · ${pct(c.participation, 1)} of the minute's volume` : ""}${ref.cap ? ` (cap ${num(ref.cap)} sh)` : ""}`,
                        tone: KIND_TONE.fill,
                      },
                    ].filter(Boolean) as any[]}
                  />
                </Section>

                <Section title="What this fill cost">
                  <table className="w-full text-xs">
                    <thead>
                      <tr className="text-left text-ink-3">
                        <th className="py-1 font-medium">Benchmark</th>
                        <th className="py-1 text-right font-medium">Price</th>
                        <th className="py-1 text-right font-medium">Cost (bps)</th>
                        <th className="py-1 text-right font-medium">Cost ($)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {Object.entries(c.benchmarks ?? {}).map(([k, b]: [string, any]) => (
                        <tr key={k} className="border-t border-line/60">
                          <td className="py-1 text-ink-2">{BENCH_LABEL[k] ?? k}</td>
                          <td className="num py-1 text-right">{px(b.price)}</td>
                          <td className="py-1 text-right"><CostCell v={b.bps} max={50} /></td>
                          <td className="num py-1 text-right">{num(b.usd, 0)}</td>
                        </tr>
                      ))}
                      <tr className="border-t border-line/60">
                        <td className="py-1 text-ink-2">Fees ${num(c.fees_usd, 2)} + commission ${num(c.commission_usd, 2)}</td>
                        <td />
                        <td className="py-1 text-right"><CostCell v={c.explicit_bps} max={10} /></td>
                        <td className="num py-1 text-right">{num((c.fees_usd ?? 0) + (c.commission_usd ?? 0), 2)}</td>
                      </tr>
                      <tr className="border-t border-line font-medium">
                        <td className="py-1">All in, vs arrival</td>
                        <td />
                        <td className="py-1 text-right"><CostCell v={c.all_in_vs_arrival_bps} max={50} /></td>
                        <td className="num py-1 text-right">{num(c.cost_usd_vs_arrival, 0)}</td>
                      </tr>
                    </tbody>
                  </table>
                  <div className="mt-1 text-[11px] text-ink-3">Positive = worse than the benchmark (a buy above it, a sell below it). Execution-date share basis.</div>
                </Section>

                <div className="grid gap-4 sm:grid-cols-2">
                  <Section title="How the price was formed (bps vs mid)">
                    {(c.formation ?? []).length ? (
                      <KV items={[...(c.formation as any[]).map((x) => [x.label, <CostCell key={x.label} v={x.bps} max={20} />] as [string, React.ReactNode]), ["= vs mid at fill", <CostCell key="tot" v={c.vs_mid_bps} max={20} />]]} />
                    ) : (
                      <div className="text-xs text-ink-3">No quote recorded at this fill.</div>
                    )}
                    <div className="mt-2">
                      <KV
                        items={[
                          ["Bid / mid / ask", `${px(c.bid)} / ${px(c.mid)} / ${px(c.ask)}`],
                          ["Half-spread", `${bps(c.half_spread_bps, 2)} bps`],
                          ...(ref.interval_volume ? ([["Minute volume", `${num(ref.interval_volume)} sh`]] as [string, React.ReactNode][]) : []),
                          ...(ref.p_fill !== undefined ? ([["P(fill) when posted", pct(ref.p_fill, 1)]] as [string, React.ReactNode][]) : []),
                          ...(ref.fill_how ? ([["How it filled", ref.fill_how]] as [string, React.ReactNode][]) : []),
                          ...(ref.learned_bps !== undefined ? ([["Cost model's order estimate", `${bps(ref.learned_bps, 2)} bps (${ref.cost_model}, ${ref.cost_model_sha})`]] as [string, React.ReactNode][]) : []),
                          ["Flags", (ref.flags ?? []).join(", ") || "none"],
                        ]}
                      />
                    </div>
                  </Section>
                  <Section title="After the fill (markouts)">
                    {Object.keys(c.markouts_bps ?? {}).length ? (
                      <KV items={Object.entries(c.markouts_bps).map(([k, v]: [string, any]) => [`Mid +${k}`, <span key={k} className="num">{bps(v, 1)} bps</span>] as [string, React.ReactNode])} />
                    ) : (
                      <div className="text-xs text-ink-3">No minute prices for this date.</div>
                    )}
                    <div className="mt-1 text-[11px] text-ink-3">+ = the price kept moving the trade&apos;s way after the fill; − = it came back (the fill paid for its timing).</div>
                  </Section>
                </div>

                <details className="rounded-md border border-line px-3 py-2 text-xs">
                  <summary className="cursor-pointer text-ink-2">Everything recorded at this fill</summary>
                  <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-all text-[11px] text-ink-2">
                    {JSON.stringify({ fill: { ...f, cost: undefined }, child_order: child ? { ...child, fills: undefined } : null }, null, 2)}
                  </pre>
                </details>
              </div>
              <div className="flex items-center justify-between gap-3 border-t border-line px-5 py-2.5 text-xs text-ink-3">
                <span>← / → for the previous / next fill</span>
                {orderPage && (
                  <Link className="inline-flex items-center gap-1 text-accent hover:underline" href={`/orders/${pm.pm_order_id}`}>
                    Full order history <ExternalLink className="h-3 w-3" />
                  </Link>
                )}
              </div>
            </>
          )}
        </DialogP.Content>
      </DialogP.Portal>
    </DialogP.Root>
  );
}

function Mini({ label, v, sub }: { label: string; v: React.ReactNode; sub?: React.ReactNode }) {
  return (
    <div className="rounded-md border border-line p-2">
      <div className="text-[10px] uppercase tracking-wide text-ink-3">{label}</div>
      <div className="mt-0.5">{v}</div>
      {sub && <div className="mt-0.5 text-[11px] text-ink-3">{sub}</div>}
    </div>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div>
      <h4 className="mb-2 text-xs font-semibold uppercase tracking-wide text-ink-2">{title}</h4>
      {children}
    </div>
  );
}

/* ---------------------------------------------------------------------------------------------- order page */
export function OrderHistoryView({ pmOrderId }: { pmOrderId: string }) {
  const q = useLineage(pmOrderId);
  const d = q.data;
  const { cm, e, estimates, range, toPx } = useCostEstimates(pmOrderId, d);
  const [pick, setPick] = React.useState<number | null>(null);
  if (q.isLoading) return <Skeleton className="h-[600px]" />;
  if (q.error) return <ErrorBox error={q.error} />;
  if (!d) return null;
  const pm = d.pm_order;
  const t = d.tca;
  const x = d.execution ?? {};
  const fills: any[] = d.fills ?? [];
  const idx = new Map(fills.map((f, i) => [f.fill_id, i]));
  const sh = x.shortfall ?? {};
  const parts = [
    { name: "Delay", ...sh.delay },
    { name: "Execution", ...sh.execution },
    { name: "Fees + comm.", ...sh.explicit },
    { name: "Opportunity", ...sh.opportunity },
    { name: "Total IS", ...sh.total },
  ].map((p) => ({ name: p.name, bps: p.bps ?? null, usd: p.usd ?? null }));
  const legRows: any[] = x.legs ?? [];
  const fillRows = (d.trader_orders as any[]).flatMap((to) =>
    (to.children as any[]).flatMap((c) => (c.fills.length ? c.fills.map((f: any) => ({ ...f, child: c, leg: to })) : [{ child: c, leg: to }])),
  );
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <Link href={`/runs/${pm.run_id}`} className="inline-flex items-center gap-1 text-xs text-ink-3 hover:text-ink">
            <ArrowLeft className="h-3 w-3" /> run {pm.run_id}
          </Link>
          <h1 className="mt-1 flex flex-wrap items-center gap-2 text-xl font-semibold text-ink">
            {t?.ticker ?? pm.permno} <Side side={pm.side} /> {num(pm.quantity)} sh · {pm.reason}
            <Status value={pm.status} />
          </h1>
          <div className="mt-0.5 text-xs text-ink-3">
            PM order {pm.pm_order_id} · executed {String(pm.exec_date).slice(0, 10)} · decision {dt(pm.decision_ts)} · deadline {dt(pm.deadline_ts)} · {x.basis}
            {pm.quantity_adjustment_factor && pm.quantity_adjustment_factor !== 1 ? ` (split factor ${pm.quantity_adjustment_factor})` : ""}
          </div>
        </div>
      </div>

      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-8">
        <Stat label="Ordered" value={<span className="num whitespace-nowrap">{num(x.ordered)}</span>} sub="shares" />
        <Stat label="Executed" value={<span className="num whitespace-nowrap">{num(x.executed)}</span>} sub={`${pct(x.fill_rate, 1)} of the order`} />
        <Stat label="Not executed" value={<span className="num whitespace-nowrap">{num(x.unexecuted)}</span>} sub={x.unexecuted > 0 ? pct(1 - (x.fill_rate ?? 0), 1) : "fully done"} />
        <Stat label="Avg price" value={<span className="num whitespace-nowrap">{px(x.avg_price)}</span>} sub={`${num(fills.length)} fills · ${usd(x.notional_usd)}`} />
        <Stat label="Arrival" value={<span className="num whitespace-nowrap">{px(t ? t.arrival_price / (pm.quantity_adjustment_factor || 1) : null)}</span>} sub={(d.trader_orders?.length ?? 0) > 1 ? "legs' arrivals, weighted by size" : "mid when the desk started"} />
        <Stat label="Close" value={<span className="num whitespace-nowrap">{px(t ? t.close_price / (pm.quantity_adjustment_factor || 1) : null)}</span>} sub="execution date" />
        <Stat label="Total cost (IS)" value={<span className="num whitespace-nowrap">{usd(sh.total?.usd)}</span>} sub={`${bps(sh.total?.bps)} bps vs decision`} hint="Implementation shortfall: delay + execution + fees and commission + opportunity on what was not executed. Positive = a cost." />
        <Stat label="Fees + commission" value={<span className="num whitespace-nowrap">${num((x.fees_usd ?? 0) + (x.commission_usd ?? 0), 0)}</span>} sub={`${bps(sh.explicit?.bps, 2)} bps`} />
      </div>

      {x.unexecuted_note && (
        <div className="rounded-lg border border-warn/40 bg-warn/10 px-4 py-2.5 text-sm text-ink-2">{x.unexecuted_note}</div>
      )}

      <div className="grid gap-4 xl:grid-cols-2">
        <Card>
          <CardHeader
            title="Price and fills"
            subtitle={`${d.chart?.bars_source ? `Minute mid from ${d.chart.bars_source}` : d.chart?.synthetic_intraday ? "Synthetic minute path" : "Day VWAP only (no minute data for this date)"} · click a fill for its history`}
          />
          <div className="p-2">
            {d.chart ? (
              <IntradayChart chart={d.chart} fills={fills} decision={d.chart.decision_price_exec_basis} arrival={d.chart.arrival_price} estimates={estimates} range={range} onFillClick={setPick} height={300} />
            ) : (
              <div className="p-6 text-xs text-ink-3">No intraday data for this date.</div>
            )}
          </div>
        </Card>
        <Card>
          <CardHeader title="How it was executed through the day" subtitle={`Cumulative shares executed · first fill ${clock(x.first_fill)}, last ${clock(x.last_fill)} ET · shaded: each trader order's window`} />
          <div className="p-2">
            {x.progress?.length ? (
              <ExecutionProgress
                points={x.progress}
                ordered={x.ordered}
                legs={legRows.map((l) => ({ label: `${l.strategy} via ${l.broker_id}`, start: l.start_ts, end: l.end_ts }))}
              />
            ) : (
              <div className="p-6 text-xs text-ink-3">Nothing executed.</div>
            )}
          </div>
        </Card>
      </div>

      <div className="grid gap-4 xl:grid-cols-2">
        <Card>
          <CardHeader title="Implementation shortfall" subtitle="bps of the decision price, with $; positive = a cost. Delay: decision → arrival; execution: arrival → fills; opportunity: the close vs decision on what was not executed." />
          <div className="p-2">
            <ShortfallBars parts={parts} />
          </div>
          <table className="w-full border-t border-line text-xs">
            <tbody>
              {parts.map((p) => (
                <tr key={p.name} className="border-b border-line/60 last:border-0">
                  <td className="px-4 py-1.5 text-ink-2">{p.name}</td>
                  <td className="px-4 py-1.5 text-right"><CostCell v={p.bps} max={100} /></td>
                  <td className="num px-4 py-1.5 text-right">{usd(p.usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
        <Card>
          <CardHeader title="Average price against each benchmark" subtitle={`${num(x.executed)} sh executed at ${px(x.avg_price)}; positive = worse than the benchmark`} />
          <table className="w-full text-xs">
            <thead>
              <tr className="text-left text-ink-3">
                <th className="px-4 py-1.5 font-medium">Benchmark</th>
                <th className="px-4 py-1.5 text-right font-medium">Price</th>
                <th className="px-4 py-1.5 text-right font-medium">Avg vs it (bps)</th>
                <th className="px-4 py-1.5 text-right font-medium">$</th>
              </tr>
            </thead>
            <tbody>
              {(x.benchmarks ?? []).map((b: any) => (
                <tr key={b.name} className="border-t border-line/60">
                  <td className="px-4 py-1.5 text-ink-2">{BENCH_LABEL[b.name] ?? b.name}</td>
                  <td className="num px-4 py-1.5 text-right">{px(b.price)}</td>
                  <td className="px-4 py-1.5 text-right"><CostCell v={b.avg_vs_bps} max={50} /></td>
                  <td className="num px-4 py-1.5 text-right">{usd(b.avg_vs_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
      </div>

      <Card>
        <CardHeader title="Trader orders (legs)" subtitle="How the desk split the order, and what each leg did" />
        <DataTable data={legRows} height="auto" className="rounded-none border-x-0 border-b-0" rowKey={(r: any) => r.trader_order_id} columns={legColumns} />
      </Card>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader title="By venue" subtitle="Share of executed shares; cost $-weighted" />
          <DataTable data={x.by_venue ?? []} height="auto" className="rounded-none border-x-0 border-b-0" rowKey={(r: any) => r.key} columns={mixColumns("Venue")} />
        </Card>
        <Card>
          <CardHeader title="By liquidity" subtitle="Crossing (REMOVE), passive (ADD), dark midpoint, auction" />
          <DataTable data={x.by_liquidity ?? []} height="auto" className="rounded-none border-x-0 border-b-0" rowKey={(r: any) => r.key} columns={mixColumns("Liquidity")} />
        </Card>
      </div>

      <CostEstimatesCard data={e} loading={cm.isLoading} toPx={toPx} />

      <OrderDetailCards d={d} />

      <Card>
        <CardHeader title={`Fills (${num(fills.length)})`} subtitle="Every child order and fill; click a fill for its history and cost" />
        <DataTable
          data={fillRows}
          height={480}
          rowKey={(r: any, i) => r.fill_id ?? `${r.child.child_order_id}${i}`}
          onRowClick={(r: any) => r.fill_id && setPick(idx.get(r.fill_id) ?? null)}
          columns={[{ header: "Leg", accessorFn: (r: any) => `${r.leg.strategy} · ${r.leg.broker_id}` }, ...orderFillColumns, ...fillCostColumns]}
        />
      </Card>

      <Card className="p-4">
        <h4 className="mb-3 text-xs font-semibold uppercase tracking-wide text-ink-2">Full timeline</h4>
        <div className="max-h-[520px] overflow-y-auto pr-1">
          <Timeline
            items={(d.timeline as any[]).map((ev, i) => ({
              key: `${ev.kind}${i}`,
              time: dt(ev.ts),
              title:
                ev.kind === "fill" && idx.has(ev.fill_id) ? (
                  <button className="text-left hover:text-accent hover:underline" onClick={() => setPick(idx.get(ev.fill_id)!)}>
                    {ev.label}
                  </button>
                ) : (
                  <span>{ev.label}</span>
                ),
              body: ev.price ? `${px(ev.price)}${ev.quantity ? ` · ${num(ev.quantity)} sh` : ""}` : undefined,
              tone: KIND_TONE[ev.kind],
            }))}
          />
          {fills.length > 200 && <div className="mt-2 text-[11px] text-ink-3">The timeline lists the first 200 fills; the table above has all {num(fills.length)}.</div>}
        </div>
      </Card>

      <FillCallout data={d} index={pick} onIndex={setPick} orderPage={false} />
    </div>
  );
}

const legColumns: Col<any>[] = [
  { header: "Strategy", accessorKey: "strategy", cell: (c) => <span className="font-medium">{c.getValue() as string}</span> },
  { header: "Broker", accessorKey: "broker_id" },
  { header: "Window (ET)", accessorFn: (r) => `${clock(r.start_ts)}–${clock(r.end_ts)}` },
  { header: "Status", accessorKey: "status", cell: (c) => <Status value={c.getValue() as string} /> },
  { header: "Qty", accessorKey: "quantity", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Filled", accessorKey: "filled", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Fill rate", accessorKey: "fill_rate", cell: (c) => pct(c.getValue(), 1), meta: { num: true } },
  { header: "Avg price", accessorKey: "avg_price", cell: (c) => px(c.getValue()), meta: { num: true } },
  { header: "Arrival", accessorKey: "arrival_price", cell: (c) => px(c.getValue()), meta: { num: true } },
  { header: "vs arrival (bps)", accessorKey: "vs_arrival_bps", cell: (c) => <CostCell v={c.getValue() as number} max={50} />, meta: { num: true } },
  { header: "vs int. VWAP (bps)", accessorKey: "vs_interval_vwap_bps", cell: (c) => <CostCell v={c.getValue() as number} max={50} />, meta: { num: true } },
  { header: "Passive", accessorKey: "passive_share", cell: (c) => pct(c.getValue(), 0), meta: { num: true } },
  { header: "Fills", accessorKey: "fills", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Comm. + fees ($)", accessorFn: (r) => (r.commission_usd ?? 0) + (r.fees_usd ?? 0), cell: (c) => num(c.getValue(), 0), meta: { num: true } },
  { header: "Rule", accessorKey: "rule", cell: (c) => <span className="text-ink-3">{(c.getValue() as string) ?? "—"}</span> },
  { header: "Not filled because", accessorKey: "why_unfilled", cell: (c) => <span className="text-ink-3">{(c.getValue() as string) ?? "—"}</span> },
];

const mixColumns = (label: string): Col<any>[] => [
  { header: label, accessorKey: "key", cell: (c) => <Badge>{c.getValue() as string}</Badge> },
  { header: "Fills", accessorKey: "fills", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Shares", accessorKey: "quantity", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Share", accessorKey: "share", cell: (c) => pct(c.getValue(), 1), meta: { num: true } },
  { header: "Avg price", accessorKey: "avg_price", cell: (c) => px(c.getValue()), meta: { num: true } },
  { header: "vs mid (bps)", accessorKey: "vs_mid_bps", cell: (c) => <CostCell v={c.getValue() as number} max={20} />, meta: { num: true } },
  { header: "vs arrival (bps)", accessorKey: "vs_arrival_bps", cell: (c) => <CostCell v={c.getValue() as number} max={50} />, meta: { num: true } },
];

const orderFillColumns: Col<any>[] = [
  { header: "Child", accessorFn: (r) => r.child.child_order_id.slice(-8), cell: (c) => <span className="font-mono">{c.getValue() as string}</span> },
  { header: "Venue", accessorFn: (r) => r.child.venue_mic },
  { header: "Type", accessorFn: (r) => r.child.order_type },
  { header: "Sent (ET)", accessorFn: (r) => clock(r.child.sent_ts) },
  { header: "Exec (ET)", accessorFn: (r) => (r.exec_ts ? clock(r.exec_ts) : "—") },
  { header: "Qty (sh)", accessorFn: (r) => r.quantity, cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Price", accessorFn: (r) => r.price, cell: (c) => px(c.getValue()), meta: { num: true } },
  { header: "Liq.", accessorKey: "liquidity" },
  { header: "Mid at exec", accessorFn: (r) => r.cost?.mid ?? r.ref_snapshot?.mid, cell: (c) => px(c.getValue()), meta: { num: true } },
  { header: "Fees + comm. ($)", accessorFn: (r) => (r.fill_id ? (r.fees_usd ?? 0) + (r.commission_usd ?? 0) : null), cell: (c) => num(c.getValue(), 2), meta: { num: true } },
  { header: "Model", accessorKey: "fill_model" },
];
