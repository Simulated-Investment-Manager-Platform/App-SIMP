"use client";

import type { EChartsOption } from "echarts";
import { ArrowLeft, ListTree } from "lucide-react";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { parseAsString, useQueryStates } from "nuqs";
import * as React from "react";

import { BooksPanel } from "@/components/BooksPanel";
import { axisStyle, EChart, ZoomableCharts } from "@/components/charts/EChart";
import { type Col, DataTable } from "@/components/DataTable";
import { Badge, Button, Card, CardHeader, DataLabel, Empty, ErrorBox, Seg, Skeleton, Stat } from "@/components/ui";
import { BUY, CATEGORICAL, INK, SELL, type Theme } from "@/lib/colors";
import { bps, day, isNum, num, pct, px, usd } from "@/lib/format";
import { useJson, useRun } from "@/lib/hooks";

type Order = {
  pm_order_id: string;
  date: string;
  permno: number;
  ticker: string | null;
  side: "BUY" | "SELL";
  reason: string;
  quantity: number;
  filled_qty: number | null;
  decision_ts: string | null;
  decision_price: number | null;
  instruction: string | null;
  urgency: string | null;
  notional: number | null;
  exec_notional: number | null;
  avg_price: number | null;
  is_bps: number | null;
  exec_cost_bps: number | null;
  main_strategy: string | null;
};

type Day = Record<string, any> & {
  date: string;
  nav: number;
  flow_usd: number | null;
  book_return: number | null;
  paper_return: number | null;
  realised_pnl_usd: number | null;
  unrealised_pnl_usd: number | null;
  income_usd: number | null;
  trading_cost_usd: number | null;
  fees_usd: number | null;
  borrow_usd: number | null;
  delay_usd: number;
  execution_usd: number;
  explicit_usd: number;
  opportunity_usd: number;
  n_orders: number;
  n_buys: number;
  n_sells: number;
  buy_notional: number;
  sell_notional: number;
};

/** One row per day with the P&L split and running totals the charts and tables read. */
type Row = Day & {
  net: number;
  unrealised_change: number | null;
  costs: number;
  shortfall: number;
  cum: { net: number; realised: number; income: number; costs: number; shortfall: number };
  book_cum: number;
  paper_cum: number | null;
  bench_cum: number | null;
};

const z = (v: unknown) => (isNum(v) ? v : 0);
const esc = (s: unknown) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c] as string);

function buildRows(daily: Day[], bench: Map<string, number>): Row[] {
  let prevNav: number | null = null;
  let prevU = 0;
  let book = 1;
  let paper: number | null = 1;
  const b0 = bench.get(daily[0]?.date);
  const cum = { net: 0, realised: 0, income: 0, costs: 0, shortfall: 0 };
  return daily.map((d, i) => {
    const split = d.realised_pnl_usd != null && d.unrealised_pnl_usd != null;
    const costs = z(d.trading_cost_usd) + z(d.fees_usd) + z(d.borrow_usd);
    const du = split ? z(d.unrealised_pnl_usd) - prevU : null;
    // the ledger identity: net = realised + Δunrealised + income − costs (= NAV change less flows)
    const net = split ? z(d.realised_pnl_usd) + (du as number) + z(d.income_usd) - costs : prevNav === null ? 0 : d.nav - prevNav - z(d.flow_usd);
    const shortfall = d.delay_usd + d.execution_usd + d.opportunity_usd;
    cum.net += net;
    cum.realised += z(d.realised_pnl_usd);
    cum.income += z(d.income_usd);
    cum.costs += costs;
    cum.shortfall += shortfall + d.explicit_usd;
    if (i > 0) {
      book *= 1 + z(d.book_return);
      paper = paper !== null && isNum(d.paper_return) ? paper * (1 + d.paper_return) : null;
    }
    prevNav = d.nav;
    if (split) prevU = z(d.unrealised_pnl_usd);
    const b = bench.get(d.date);
    return {
      ...d,
      net,
      unrealised_change: du,
      costs,
      shortfall,
      cum: { ...cum },
      book_cum: book - 1,
      paper_cum: paper === null ? null : paper - 1,
      bench_cum: isNum(b) && isNum(b0) ? b / b0 - 1 : null,
    };
  });
}

function orderLines(list: Order[], side: "BUY" | "SELL", n: number): string {
  const xs = list.filter((o) => o.side === side).slice(0, n);
  if (!xs.length) return "";
  const col = side === "BUY" ? "#3987e5" : "#d95926";
  return (
    `<div style="margin-top:4px;font-weight:600;color:${col}">${side === "BUY" ? "Bought" : "Sold"}</div>` +
    xs
      .map(
        (o) =>
          `<div style="display:flex;justify-content:space-between;gap:16px"><span>${esc(o.ticker ?? o.permno)} <span style="opacity:.6">${esc(o.reason)}</span></span><span>${usd(o.notional)}</span></div>`,
      )
      .join("")
  );
}

/* ---------------------------------------------------------------- return chart with decision markers */
function DecisionChart({ rows, orders, onPick, picked }: { rows: Row[]; orders: Record<string, Order[]>; onPick: (d: string) => void; picked: string | null }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => {
      const byDate = new Map(rows.map((r) => [r.date, r]));
      const traded = rows.filter((r) => r.n_orders > 0);
      const maxN = Math.max(1, ...traded.map((r) => r.buy_notional + r.sell_notional));
      const marker = (r: Row) => {
        const buyHeavy = r.buy_notional >= r.sell_notional;
        return {
          value: [r.date, r.book_cum],
          symbol: "triangle",
          symbolRotate: buyHeavy ? 0 : 180,
          symbolSize: 5 + 13 * Math.sqrt((r.buy_notional + r.sell_notional) / maxN),
          itemStyle: {
            color: buyHeavy ? BUY(t) : SELL(t),
            borderColor: r.date === picked ? INK[t].primary : "transparent",
            borderWidth: r.date === picked ? 2 : 0,
          },
        };
      };
      return {
        legend: { data: ["Book", "Paper (decision prices, no costs)", "S&P 500 (TR)", "Trades"] },
        grid: { left: 56, right: 16, top: 32, bottom: 32 },
        tooltip: {
          trigger: "axis",
          confine: true,
          formatter: (ps: any) => {
            const arr = Array.isArray(ps) ? ps : [ps];
            const d = String(arr[0]?.value?.[0] ?? "").slice(0, 10);
            const r = byDate.get(d);
            if (!r) return "";
            const os = orders[d] ?? [];
            const head =
              `<div style="font-weight:600">${d}</div>` +
              `<div>Book ${pct(r.book_cum)} · paper ${pct(r.paper_cum)} · S&amp;P ${pct(r.bench_cum)}</div>` +
              `<div>Net P&amp;L ${usd(r.net, 2)} · realised ${usd(r.realised_pnl_usd, 2)} · costs ${usd(-r.costs, 2)}</div>`;
            if (!r.n_orders) return head;
            return (
              head +
              `<div style="margin-top:4px">${r.n_buys} buys ${usd(r.buy_notional)} · ${r.n_sells} sells ${usd(r.sell_notional)}</div>` +
              orderLines(os, "BUY", 5) +
              orderLines(os, "SELL", 5) +
              `<div style="margin-top:4px;opacity:.6">Click a marker for the full list</div>`
            );
          },
        },
        xAxis: { type: "time", ...axisStyle(t), splitLine: { show: false } },
        yAxis: { type: "value", scale: true, ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => `${(v * 100).toFixed(1)}%` } },
        series: [
          { name: "Book", type: "line", showSymbol: false, lineStyle: { width: 2 }, color: CATEGORICAL[t][0], data: rows.map((r) => [r.date, r.book_cum]), z: 3 },
          { name: "Paper (decision prices, no costs)", type: "line", showSymbol: false, lineStyle: { width: 1.5, type: "dashed" }, color: CATEGORICAL[t][2], data: rows.filter((r) => r.paper_cum !== null).map((r) => [r.date, r.paper_cum]) },
          { name: "S&P 500 (TR)", type: "line", showSymbol: false, lineStyle: { width: 1.5 }, color: INK[t].muted, data: rows.filter((r) => r.bench_cum !== null).map((r) => [r.date, r.bench_cum]) },
          { name: "Trades", type: "scatter", color: BUY(t), data: traded.map(marker) as any, z: 4 },
        ],
      };
    },
    [rows, orders, picked],
  );
  const click = React.useCallback((p: any) => {
    const d = String(p?.value?.[0] ?? "").slice(0, 10);
    if (d) onPick(d);
  }, [onPick]);
  return <EChart option={option} height={340} onClick={click} ariaLabel="Book cumulative return against its paper portfolio and the S&P 500, with a marker on every trading day" />;
}

/* ---------------------------------------------------------------- P&L split */
function PnlChart({ rows, mode, split }: { rows: Row[]; mode: "cumulative" | "daily"; split: boolean }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => {
      const c = CATEGORICAL[t];
      const money = (v: unknown) => usd(Number(v), 2);
      const only = (xs: any[]) => xs.filter((x) => split || !["Realised", "Unrealised", "Δ Unrealised", "Income"].includes(x.name ?? x));
      if (mode === "cumulative") {
        return {
          legend: { data: only(["Net", "Realised", "Unrealised", "Income", "Costs paid", "Implementation shortfall"]) },
          tooltip: { trigger: "axis", valueFormatter: money },
          xAxis: { type: "time", ...axisStyle(t), splitLine: { show: false } },
          yAxis: { type: "value", ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => usd(v, 0) } },
          series: only([
            { name: "Net", type: "line", showSymbol: false, lineStyle: { width: 2.5 }, color: INK[t].primary, data: rows.map((r) => [r.date, r.cum.net]) },
            { name: "Realised", type: "line", showSymbol: false, color: c[0], data: rows.map((r) => [r.date, r.cum.realised]) },
            { name: "Unrealised", type: "line", showSymbol: false, color: c[2], data: rows.map((r) => [r.date, r.unrealised_pnl_usd]) },
            { name: "Income", type: "line", showSymbol: false, color: c[3], data: rows.map((r) => [r.date, r.cum.income]) },
            { name: "Costs paid", type: "line", showSymbol: false, color: c[1], data: rows.map((r) => [r.date, -r.cum.costs]) },
            { name: "Implementation shortfall", type: "line", showSymbol: false, lineStyle: { type: "dashed" }, color: c[7], data: rows.map((r) => [r.date, -r.cum.shortfall]) },
          ]),
        };
      }
      const bar = (name: string, color: string, f: (r: Row) => number | null) => ({ name, type: "bar" as const, stack: "pnl", barMaxWidth: 6, color, data: rows.map((r) => [r.date, f(r)]) });
      return {
        legend: { data: only(["Realised", "Δ Unrealised", "Income", "Costs paid", "Net"]) },
        tooltip: { trigger: "axis", valueFormatter: money },
        xAxis: { type: "time", ...axisStyle(t), splitLine: { show: false } },
        yAxis: { type: "value", ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => usd(v, 0) } },
        series: only([
          bar("Realised", c[0], (r) => r.realised_pnl_usd),
          bar("Δ Unrealised", c[2], (r) => r.unrealised_change),
          bar("Income", c[3], (r) => r.income_usd),
          bar("Costs paid", c[1], (r) => -r.costs),
          { name: "Net", type: "line", showSymbol: false, lineStyle: { width: 1.5 }, color: INK[t].primary, data: rows.map((r) => [r.date, r.net]) },
        ]),
      };
    },
    [rows, mode, split],
  );
  return <EChart option={option} height={280} ariaLabel={`Book P&L split into realised, unrealised, income and costs (${mode})`} />;
}

function ExposureChart({ rows }: { rows: Row[] }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => ({
      legend: { data: ["Long", "Short", "Cash"] },
      tooltip: { trigger: "axis", valueFormatter: (v) => usd(Number(v)) },
      xAxis: { type: "time", ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: "value", ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => usd(v, 0) } },
      series: [
        { name: "Long", type: "line", showSymbol: false, areaStyle: { opacity: 0.15 }, color: CATEGORICAL[t][0], data: rows.map((r) => [r.date, r.long_value]) },
        { name: "Short", type: "line", showSymbol: false, areaStyle: { opacity: 0.15 }, color: CATEGORICAL[t][1], data: rows.map((r) => [r.date, -z(r.short_value)]) },
        { name: "Cash", type: "line", showSymbol: false, color: INK[t].muted, data: rows.map((r) => [r.date, r.cash]) },
      ],
    }),
    [rows],
  );
  return <EChart option={option} height={220} ariaLabel="Book long and short market value and cash" />;
}

/* ---------------------------------------------------------------- one day's decisions */
function DayPanel({ runId, book, row, orders }: { runId: string; book: string; row: Row; orders: Order[] }) {
  const router = useRouter();
  const cols: Col<Order>[] = [
    { header: "Ticker", accessorFn: (o) => o.ticker ?? o.permno },
    { header: "Reason", accessorKey: "reason" },
    { header: "Shares", accessorKey: "quantity", cell: (c) => num(c.getValue()), meta: { num: true } },
    { header: "Notional", accessorKey: "notional", cell: (c) => usd(c.getValue(), 2), meta: { num: true } },
    { header: "Decision px", accessorKey: "decision_price", cell: (c) => px(c.getValue()), meta: { num: true } },
    { header: "Avg fill", accessorKey: "avg_price", cell: (c) => px(c.getValue()), meta: { num: true } },
    { header: "Filled", accessorFn: (o) => (o.quantity ? z(o.filled_qty) / o.quantity : null), cell: (c) => pct(c.getValue(), 0), meta: { num: true } },
    { header: "IS (bps)", accessorKey: "is_bps", cell: (c) => bps(c.getValue()), meta: { num: true } },
    { header: "Desk", accessorKey: "main_strategy" },
  ];
  const side = (s: "BUY" | "SELL") => orders.filter((o) => o.side === s);
  const shown = orders.length;
  return (
    <Card>
      <CardHeader
        title={`${book} on ${row.date}`}
        subtitle={`${row.n_buys} buys (${usd(row.buy_notional)}) · ${row.n_sells} sells (${usd(row.sell_notional)})${shown < row.n_orders ? ` · largest ${shown} shown` : ""}. Click an order for its full chain.`}
        right={
          <Link href={`/blotter?run=${runId}&book=${book}&date=${row.date}`}>
            <Button><ListTree className="h-4 w-4" /> All {row.n_orders} in blotter</Button>
          </Link>
        }
      />
      <div className="space-y-4 p-4">
        <div className="grid grid-cols-2 gap-2 md:grid-cols-4 lg:grid-cols-8">
          {(
            [
              ["Net P&L", row.net],
              ["Realised", row.realised_pnl_usd],
              ["Δ Unrealised", row.unrealised_change],
              ["Income", row.income_usd],
              ["Trading costs", -z(row.trading_cost_usd)],
              ["Fees", -z(row.fees_usd)],
              ["Borrow", -z(row.borrow_usd)],
              ["Shortfall vs decision", -(row.shortfall + row.explicit_usd)],
            ] as [string, number | null][]
          ).map(([l, v]) => (
            <div key={l} className="rounded-md border border-line p-2">
              <div className="text-[10px] uppercase text-ink-3">{l}</div>
              <div className={`num text-sm ${isNum(v) && v < 0 ? "text-critical" : ""}`}>{usd(v, 2)}</div>
            </div>
          ))}
        </div>
        {(["BUY", "SELL"] as const).map((s) =>
          side(s).length ? (
            <div key={s}>
              <div className="mb-1 text-xs font-semibold" style={{ color: s === "BUY" ? BUY() : SELL() }}>{s === "BUY" ? "Bought" : "Sold"}</div>
              <DataTable data={side(s)} columns={cols} height="auto" rowKey={(o) => o.pm_order_id} onRowClick={(o) => router.push(`/orders/${o.pm_order_id}`)} />
            </div>
          ) : null,
        )}
        {!orders.length && <div className="text-xs text-ink-3">No orders from this book on this day.</div>}
      </div>
    </Card>
  );
}

/* ---------------------------------------------------------------- page */
export default function BooksPage() {
  const { runId } = useParams<{ runId: string }>();
  const run = useRun(runId);
  const r = run.data as any;
  const list: any[] = r?.summary?.books?.books ?? [];
  const [q, setQ] = useQueryStates({ book: parseAsString, day: parseAsString });
  const book = q.book ?? list[0]?.book_id ?? null;
  const [mode, setMode] = React.useState<"cumulative" | "daily">("cumulative");
  const detail = useJson<any>(["book", runId, book], book ? `/runs/${runId}/books/${book}` : null, { top: 25 });
  const nav = useJson<any[]>(["nav", runId], `/runs/${runId}/nav`);
  const bench = React.useMemo(() => new Map<string, number>((nav.data ?? []).map((x: any) => [String(x.date).slice(0, 10), x.bench_level])), [nav.data]);
  const rows = React.useMemo(() => (detail.data?.daily?.length ? buildRows(detail.data.daily, bench) : []), [detail.data, bench]);
  const orders: Record<string, Order[]> = detail.data?.orders ?? {};
  const pick = React.useCallback((d: string) => setQ({ day: d }), [setQ]);
  const picked = q.day ?? [...rows].reverse().find((x) => x.n_orders > 0)?.date ?? null;
  const pickedRow = rows.find((x) => x.date === picked);

  if (run.isLoading) return <Skeleton className="h-96" />;
  if (run.error || !r) return <ErrorBox error={run.error ?? "run not found"} />;
  if (!list.length) return <Empty title="This run has no PM book reports" detail="Book reports are written when a run finishes its analyse stage." href={`/runs/${runId}`} action="Back to the run" />;

  const last = rows[rows.length - 1];
  const rep = detail.data?.report ?? list.find((b) => b.book_id === book);
  const noSplit = rows.length > 0 && rows.every((x) => x.realised_pnl_usd == null);
  const tableCols: Col<Row>[] = [
    { header: "Date", accessorKey: "date", cell: (c) => day(c.getValue()) },
    { header: "NAV", accessorKey: "nav", cell: (c) => usd(c.getValue(), 2), meta: { num: true } },
    { header: "Return", accessorKey: "book_return", cell: (c) => pct(c.getValue(), 2), meta: { num: true } },
    { header: "Net P&L", accessorKey: "net", cell: (c) => usd(c.getValue(), 2), meta: { num: true } },
    { header: "Realised", accessorKey: "realised_pnl_usd", cell: (c) => usd(c.getValue(), 2), meta: { num: true } },
    { header: "Δ Unrealised", accessorKey: "unrealised_change", cell: (c) => usd(c.getValue(), 2), meta: { num: true } },
    { header: "Income", accessorKey: "income_usd", cell: (c) => usd(c.getValue(), 2), meta: { num: true } },
    { header: "Costs paid", accessorKey: "costs", cell: (c) => usd(c.getValue(), 2), meta: { num: true } },
    { header: "Shortfall", accessorFn: (x) => x.shortfall + x.explicit_usd, cell: (c) => usd(c.getValue(), 2), meta: { num: true } },
    { header: "Buys", accessorKey: "n_buys", cell: (c) => num(c.getValue()), meta: { num: true } },
    { header: "Sells", accessorKey: "n_sells", cell: (c) => num(c.getValue()), meta: { num: true } },
    { header: "Traded", accessorFn: (x) => x.buy_notional + x.sell_notional, cell: (c) => usd(c.getValue()), meta: { num: true } },
  ];

  return (
    <ZoomableCharts>
      <div className="space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <div className="flex items-center gap-2">
              <Link href={`/runs/${runId}`} className="text-ink-3 hover:text-ink"><ArrowLeft className="h-4 w-4" /></Link>
              <h1 className="text-xl font-semibold">PM books · {r.name}</h1>
              <DataLabel label={r.data_label} />
            </div>
            <div className="mt-1 font-mono text-xs text-ink-3">{r.run_id} · {list.length} books on one desk</div>
          </div>
          {list.length > 1 && <Seg value={book ?? ""} options={list.map((b) => ({ value: b.book_id, label: b.book_id }))} onChange={(b) => setQ({ book: b, day: null })} />}
        </div>

        {detail.error && <ErrorBox error={detail.error} />}
        {detail.isLoading || !last ? (
          <Skeleton className="h-96" />
        ) : (
          <>
            {noSplit && (
              <div className="rounded-md border border-line bg-raised p-3 text-xs text-ink-2">
                This run was made before books recorded realised and unrealised P&amp;L: net P&amp;L, costs and decisions are shown; replay the run for the split.
              </div>
            )}
            <div className="grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-8">
              <Stat label="Net P&L" value={<span className="num">{usd(last.cum.net, 2)}</span>} sub={`return ${pct(last.book_cum)}`} />
              <Stat label="vs S&P 500" value={<span className="num">{bps(rep?.performance?.active_return_bps, 0)} bps/yr</span>} sub={`IR ${num(rep?.performance?.information_ratio, 2)} · TE ${bps(rep?.performance?.te_bps, 0)}`} />
              <Stat label="Realised" value={<span className="num">{usd(noSplit ? null : last.cum.realised, 2)}</span>} />
              <Stat label="Unrealised" value={<span className="num">{usd(last.unrealised_pnl_usd, 2)}</span>} sub="open positions now" />
              <Stat label="Income" value={<span className="num">{usd(noSplit ? null : last.cum.income, 2)}</span>} sub="dividends, net of short payments" />
              <Stat label="Costs paid" value={<span className="num">{usd(-last.cum.costs, 2)}</span>} sub="commissions, fees, borrow" />
              <Stat label="Shortfall vs decision" value={<span className="num">{usd(-last.cum.shortfall, 2)}</span>} sub="delay + execution + explicit + missed" hint="Implementation shortfall in dollars against the PM's decision prices. Delay and execution are already inside realised and unrealised P&L through the fill prices; missed trades are the paper gain of what was not filled." />
              <Stat label="Paper gap" value={<span className="num">{bps(rep?.implementation?.gap_bps_pa, 0)} bps/yr</span>} sub={`paper ${pct(last.paper_cum)}`} />
            </div>

            <Card>
              <CardHeader title="Decisions on the chart" subtitle="Cumulative return. ▲ a day the book bought more than it sold, ▼ sold more; size is notional traded. Hover for what it bought and sold, click for the day." />
              <div className="p-3">
                <DecisionChart rows={rows} orders={orders} onPick={pick} picked={picked} />
              </div>
            </Card>

            {pickedRow && book && <DayPanel runId={runId} book={book} row={pickedRow} orders={orders[pickedRow.date] ?? []} />}

            <div className="grid gap-4 xl:grid-cols-[2fr_1fr]">
              <Card>
                <CardHeader
                  title="P&L"
                  subtitle="Net = realised + Δ unrealised + income − costs paid (average cost per book). Implementation shortfall is shown for reference: it is already inside realised and unrealised."
                  right={<Seg value={mode} options={[{ value: "cumulative", label: "Cumulative" }, { value: "daily", label: "Daily" }]} onChange={setMode} />}
                />
                <div className="p-3"><PnlChart rows={rows} mode={mode} split={!noSplit} /></div>
              </Card>
              <Card>
                <CardHeader title="Exposure" subtitle="Long and short market value and cash" />
                <div className="p-3"><ExposureChart rows={rows} /></div>
              </Card>
            </div>

            <Card>
              <CardHeader title="Day by day" subtitle="Click a day to see its decisions above." right={<Badge>{rows.filter((x) => x.n_orders > 0).length} trading days</Badge>} />
              <div className="p-3">
                <DataTable data={[...rows].reverse()} columns={tableCols} height={420} rowKey={(x) => x.date} onRowClick={(x) => { pick(x.date); window.scrollTo({ top: 0, behavior: "smooth" }); }} />
              </div>
            </Card>

            <BooksPanel books={r.summary.books} />
          </>
        )}
      </div>
    </ZoomableCharts>
  );
}
