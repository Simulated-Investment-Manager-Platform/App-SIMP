"use client";

import * as React from "react";

import { type Col, DataTable } from "@/components/DataTable";
import { Badge, Card, CardHeader, CostCell, Empty, ErrorBox, Seg, Skeleton, Stat } from "@/components/ui";
import { useJson } from "@/lib/hooks";
import { bps, num, pct, usd } from "@/lib/format";

const START = (b: number | null | undefined) => {
  if (b === null || b === undefined) return "—";
  const m = 9 * 60 + 30 + 30 * b;
  return `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
};

/** Every registered model's score on the Lab's held-out replayed orders: the clean comparison, run or no run. */
function LabLeaderboard() {
  const q = useJson(["cost-models"], "/tca/cost-models");
  const rows = ((q.data?.models ?? []) as any[])
    .filter((m) => (m.role ?? "estimate") === "estimate" && m.scores)
    .map((m) => ({ ...m, ld: m.scores["later days"] ?? {}, un: m.scores["unseen names"] ?? {} }))
    .sort((a, b) => (a.ld.MAE ?? 1e9) - (b.ld.MAE ?? 1e9));
  if (q.isLoading) return <Skeleton className="h-24" />;
  if (!rows.length) return null;
  const cols: Col<any>[] = [
    { header: "Model", accessorKey: "name", cell: (c) => <span className="font-medium">{c.getValue()}</span> },
    { header: "Kind", accessorKey: "kind", cell: (c) => <span className="text-ink-3">{c.getValue()}</span> },
    { header: "R² later days", accessorFn: (r) => r.ld.R2, cell: (c) => <span className="num">{num(c.getValue(), 3)}</span>, meta: { num: true } },
    { header: "R² unseen names", accessorFn: (r) => r.un.R2, cell: (c) => <span className="num">{num(c.getValue(), 3)}</span>, meta: { num: true } },
    { header: "Mean abs error (bps)", accessorFn: (r) => r.ld.MAE, cell: (c) => <span className="num">{num(c.getValue(), 2)}</span>, meta: { num: true } },
    { header: "Bias (bps)", accessorFn: (r) => r.ld.bias, cell: (c) => <CostCell v={c.getValue()} max={5} />, meta: { num: true } },
    {
      header: "Rises with size",
      accessorFn: (r) => r.scores?.falls_with_size,
      cell: (c) => (c.getValue() === 0 ? <Badge tone="good">always</Badge> : <Badge tone="warn">not for {pct(c.getValue(), 1)}</Badge>),
    },
    { header: "What it is", accessorKey: "description", cell: (c) => <span className="text-[11px] text-ink-3">{c.getValue()}</span> },
  ];
  return (
    <>
      <CardHeader
        title="Lab leaderboard"
        subtitle="Each model on held-out replayed orders (research/tca_model notebook 03): the last quarter of the days, and names never seen in training · sorted by mean absolute error"
        className="border-t"
      />
      <DataTable data={rows} height="auto" className="rounded-none border-x-0 border-b-0" columns={cols} rowKey={(r: any) => r.name} />
    </>
  );
}

/** Pre-trade cost models (docs/tca-regression.md): what each model predicted for this run's orders, against what
 * they cost (execution vs arrival, fees excluded), and which model came closest. */
export function CostModelPanel({ runId, onPick }: { runId: string; onPick?: (pmOrderId: string) => void }) {
  const [actual, setActual] = React.useState<"vwap" | "arrival">("vwap");
  const q = useJson(["tca-cost-models", runId], `/runs/${runId}/tca/cost-models`, { actual });
  const [view, setView] = React.useState<"models" | "size" | "orders">("models");
  if (q.error) return <ErrorBox error={q.error} />;
  if (q.isLoading) return <Skeleton className="h-40" />;
  const d = q.data;
  const header = (
    <CardHeader
      title="Pre-trade cost models vs realised"
      subtitle={`What each model predicted for this run's continuous orders, against their realised cost (${d?.actual_definition ?? "…"}) · weighted by executed $`}
      right={d?.best ? <Badge tone="good">closest: {d.best}</Badge> : undefined}
    />
  );
  if (!d?.available || !d.models?.length) {
    return (
      <Card>
        {header}
        <Empty
          title={d?.available ? "No continuous orders with features to compare" : "Cost models unavailable for this run"}
          detail={d?.reason ?? `${num(d?.orders)} orders · ${num(d?.not_continuous)} auction or principal (the models price continuous trading) · ${num(d?.no_inputs)} without daily inputs`}
        />
        <LabLeaderboard />
      </Card>
    );
  }
  const models = d.models as any[];
  const ranked = [...models].filter((m) => m.mae_bps !== null).sort((a, b) => a.mae_bps - b.mae_bps);
  // per-order and by-size columns: only models that priced something here, closest first
  const names = ranked.map((m) => m.name);
  const unpriced = models.filter((m) => m.mae_bps === null).length;
  const maxPred = Math.max(...models.map((m) => Math.abs(m.predicted_bps ?? 0)), Math.abs(d.models[0]?.actual_bps ?? 0), 1);
  const realised = models[0]?.actual_bps;
  const modelCols: Col<any>[] = [
    {
      header: "Model",
      accessorKey: "name",
      cell: (c) => (
        <span className="flex items-center gap-2">
          <span className="font-medium">{c.getValue()}</span>
          {c.getValue() === d.best && <Badge tone="good">closest</Badge>}
          {c.row.original.name === "simp_t1" && <Badge tone="neutral">SIMP today</Badge>}
          {c.row.original.needs_history === false && c.row.original.name !== "simp_t1" && <Badge tone="neutral">any date</Badge>}
        </span>
      ),
    },
    {
      header: "Orders priced",
      accessorKey: "coverage",
      cell: (c) => (
        <span className={(c.getValue() ?? 0) < 0.9 ? "num text-warn" : "num"} title={c.row.original.needs_history ? "reads the 30-minute history: orders from 2026-03-16 only" : "daily inputs: every date"}>
          {pct(c.getValue(), 0)}
        </span>
      ),
      meta: { num: true },
    },
    {
      header: "Predicted (bps)",
      accessorKey: "predicted_bps",
      cell: (c) => (
        <span className="flex items-center justify-end gap-2">
          <span className="h-1.5 rounded bg-accent/60" style={{ width: `${(Math.abs(c.getValue() ?? 0) / maxPred) * 80}px` }} />
          <span className="num">{bps(c.getValue(), 2)}</span>
        </span>
      ),
      meta: { num: true },
    },
    { header: "Realised (bps)", accessorKey: "actual_bps", cell: (c) => <span className="num text-ink-3">{bps(c.getValue(), 2)}</span>, meta: { num: true } },
    { header: "Bias", accessorKey: "bias_bps", cell: (c) => <CostCell v={c.getValue()} max={10} />, meta: { num: true } },
    { header: "Mean abs error", accessorKey: "mae_bps", cell: (c) => <span className="num">{num(c.getValue(), 2)}</span>, meta: { num: true } },
    { header: "Closest on", accessorKey: "closest_share", cell: (c) => <span className="num">{pct(c.getValue(), 1)}</span>, meta: { num: true } },
    { header: "Correlation", accessorKey: "corr", cell: (c) => <span className="num">{num(c.getValue(), 2)}</span>, meta: { num: true } },
    {
      header: "Lab test R² (later days / unseen names)",
      accessorFn: (r) => r.test_scores?.["later days"]?.R2,
      cell: (c) => {
        const s = c.row.original.test_scores;
        return s ? <span className="num text-ink-3">{num(s["later days"]?.R2, 2)} / {num(s["unseen names"]?.R2, 2)}</span> : <span className="text-ink-3">—</span>;
      },
      meta: { num: true },
    },
    {
      header: "Rises with size",
      accessorKey: "monotone_in_size",
      cell: (c) => (c.getValue() === true ? <Badge tone="good">yes</Badge> : c.getValue() === false ? <Badge tone="warn">no</Badge> : <span className="text-ink-3">—</span>),
    },
  ];
  const sizeCols: Col<any>[] = [
    { header: "Size (% ADV)", accessorKey: "size_bucket" },
    { header: "Orders", accessorKey: "orders", cell: (c) => num(c.getValue()), meta: { num: true } },
    { header: "Realised", accessorKey: "actual_bps", cell: (c) => <span className="num font-medium">{bps(c.getValue(), 2)}</span>, meta: { num: true } },
    ...names.map(
      (n): Col<any> => ({ header: n, accessorKey: n, cell: (c) => <span className="num">{bps(c.getValue(), 2)}</span>, meta: { num: true } }),
    ),
  ];
  const orderCols: Col<any>[] = [
    { header: "Date", accessorKey: "date" },
    { header: "Ticker", accessorKey: "ticker" },
    { header: "Side", accessorKey: "side" },
    { header: "Executed", accessorKey: "exec_notional", cell: (c) => usd(c.getValue()), meta: { num: true } },
    { header: "% ADV", accessorKey: "pct_adv", cell: (c) => pct(c.getValue(), 2), meta: { num: true } },
    { header: "Strategy", accessorKey: "main_strategy" },
    { header: "Start", accessorKey: "start_bucket", cell: (c) => START(c.getValue()) },
    { header: "vs VWAP", accessorKey: "vwap_cost_bps", cell: (c) => <span className={d.actual === "vwap" ? "num font-medium" : "num text-ink-3"}>{bps(c.getValue(), 1)}</span>, meta: { num: true } },
    { header: "vs arrival", accessorKey: "execution_bps", cell: (c) => <span className={d.actual === "arrival" ? "num font-medium" : "num text-ink-3"}>{bps(c.getValue(), 1)}</span>, meta: { num: true } },
    ...((d.orders_detail ?? []).some((r: any) => r.pred__hgb_q10 !== null && r.pred__hgb_q10 !== undefined)
      ? [{ header: "Range 10–90%", accessorFn: (r: any) => `${bps(r.pred__hgb_q10, 1)} to ${bps(r.pred__hgb_q90, 1)}`, meta: { num: true } } as Col<any>]
      : []),
    ...names.map(
      (n): Col<any> => ({
        header: n,
        accessorKey: `pred__${n}`,
        cell: (c) => <span className={c.row.original.closest === n ? "num font-semibold text-good" : "num"}>{bps(c.getValue(), 1)}</span>,
        meta: { num: true },
      }),
    ),
  ];
  return (
    <Card>
      {header}
      <div className="grid grid-cols-2 gap-3 p-4 lg:grid-cols-5">
        <Stat label="Realised cost" value={<span className="num">{bps(realised, 2)} bps</span>} sub={d.actual === "vwap" ? "vs interval VWAP" : "vs arrival, fees excluded"} />
        <Stat label="Closest model" value={d.best ?? "—"} sub={ranked[0] ? `mean abs error ${num(ranked[0].mae_bps, 2)} bps · bias ${bps(ranked[0].bias_bps, 2)}` : undefined} />
        <Stat
          label="Orders compared"
          value={<span className="num">{num(d.compared)}</span>}
          sub={`of ${num(d.orders)} · ${num(d.not_continuous)} auction/principal${d.daily_only ? ` · ${num(d.daily_only)} before the 30-min history (daily-input models only)` : ""}`}
          hint="Models on daily inputs price every continuous order; the ones reading the 30-minute history only orders from 2026-03-16. Each model's bias and error are on the orders it priced; 'closest' ranks only models that priced at least 90% of them."
        />
        <Stat label="Models" value={<span className="num">{num(models.length)}</span>} sub="SIMP's T1 formula + registered models" hint="Register more with: simp data register-tca-models ../research/tca_model/models" />
        <Stat label="Execution model" value={d.execution_model ?? "—"} sub={`features from snapshot ${d.snapshot}`} hint={d.snapshot_note ?? undefined} />
      </div>
      {d.actual === "arrival" && (
        <div className="mx-4 mb-3 rounded border border-line bg-raised px-3 py-2 text-[12px] text-ink-2">
          Against arrival, each order also carries the stock&apos;s move while it worked (often ±100 bps), which no cost model predicts: per-order
          &quot;closest&quot; is then mostly luck. Against the interval VWAP that move mostly cancels.
        </div>
      )}
      {d.execution_model === "T1" && (
        <div className="mx-4 mb-3 rounded border border-warn/40 bg-warn/10 px-3 py-2 text-[12px] text-ink-2">
          This run&apos;s realised costs come from {d.charged_cost_model ? <b>{d.charged_cost_model}</b> : <>SIMP&apos;s T1 formula, so <b>simp_t1</b> is close by construction</>}
          {d.charged_cost_model ? ", which T1 charged as each order's cost: that model is close by construction" : ""}. Compare the models on a plain T2
          run (replays real intraday data), or against the Lab test scores in the table.
        </div>
      )}
      {d.execution_model === "T2" && d.charged_cost_model && (
        <div className="mx-4 mb-3 rounded border border-warn/40 bg-warn/10 px-3 py-2 text-[12px] text-ink-2">
          T2 hybrid: real minute prices plus <b>{d.charged_cost_model}</b>&apos;s cost beyond the half-spread on crossing slices. The realised costs
          partly come from that model, so it looks closer than it is; judge the models on a plain T2 run.
        </div>
      )}
      <div className="flex flex-wrap items-center gap-3 border-t border-line px-4 py-2">
        <Seg
          value={actual}
          onChange={(v) => setActual(v)}
          options={[
            { value: "vwap", label: "Realised vs interval VWAP" },
            { value: "arrival", label: "Realised vs arrival" },
          ]}
        />
        <Seg
          value={view}
          onChange={(v) => setView(v)}
          options={[
            { value: "models", label: "Models" },
            { value: "size", label: "By size" },
            { value: "orders", label: "Orders" },
          ]}
        />
        <span className="text-[11px] text-ink-3">
          {view === "orders" ? `Largest ${num(d.orders_detail?.length)} orders by executed $ · the closest model's prediction in green · click an order for its timeline` : "Sorted by mean absolute error"}
          {view !== "models" && unpriced > 0 ? ` · ${unpriced} models without estimates here (they need the 30-minute history) not shown` : ""}
        </span>
      </div>
      {view === "models" && (
        <DataTable data={ranked.concat(models.filter((m) => m.mae_bps === null))} height="auto" className="rounded-none border-x-0 border-b-0" columns={modelCols} rowKey={(r: any) => r.name} />
      )}
      {view === "size" && <DataTable data={d.by_size ?? []} height="auto" className="rounded-none border-x-0 border-b-0" columns={sizeCols} rowKey={(r: any) => String(r.size_bucket)} />}
      {view === "orders" && (
        <DataTable
          data={d.orders_detail ?? []}
          height={420}
          className="rounded-none border-x-0 border-b-0"
          columns={orderCols}
          rowKey={(r: any) => r.pm_order_id}
          onRowClick={onPick ? (r: any) => onPick(r.pm_order_id) : undefined}
        />
      )}
      <LabLeaderboard />
    </Card>
  );
}
