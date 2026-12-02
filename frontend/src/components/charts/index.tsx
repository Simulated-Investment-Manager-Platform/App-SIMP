"use client";

import type { EChartsOption } from "echarts";
import * as React from "react";

import { axisStyle, EChart } from "@/components/charts/EChart";
import { BUY, CATEGORICAL, costColor, divergingStops, INK, SELL, type Theme } from "@/lib/colors";
import { bps, usd } from "@/lib/format";

const tipBps = (v: number) => `${bps(v)} bps`;

/* ---------------------------------------------------------------- NAV vs benchmark (indexed) */
export function NavChart({ data }: { data: { date: string; fund_level: number; bench_level: number }[] }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => ({
      legend: { data: ["Fund (unit NAV, net)", "Benchmark (TR)"] },
      tooltip: { trigger: "axis", valueFormatter: (v) => (typeof v === "number" ? ((v - 1) * 100).toFixed(2) + "%" : String(v)) },
      xAxis: { type: "time", ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: "value", scale: true, ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => `${((v - 1) * 100).toFixed(0)}%` } },
      series: [
        { name: "Fund (unit NAV, net)", type: "line", showSymbol: false, lineStyle: { width: 2 }, color: CATEGORICAL[t][0], data: data.map((d) => [d.date, d.fund_level]) },
        { name: "Benchmark (TR)", type: "line", showSymbol: false, lineStyle: { width: 2 }, color: CATEGORICAL[t][1], data: data.map((d) => [d.date, d.bench_level]) },
      ],
    }),
    [data],
  );
  return <EChart option={option} height={300} ariaLabel="Fund unit NAV versus benchmark, indexed to the window start" />;
}

/* ---------------------------------------------------------------- Active return (daily bars) + rolling TE line are separate charts */
export function ActiveChart({ data }: { data: { date: string; active: number }[] }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => ({
      tooltip: { trigger: "axis", valueFormatter: (v) => tipBps(Number(v)) },
      xAxis: { type: "time", ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: "value", name: "bps", ...axisStyle(t) },
      series: [
        {
          name: "Daily active return",
          type: "bar",
          barMaxWidth: 3,
          data: data.map((d) => ({ value: [d.date, d.active * 1e4], itemStyle: { color: d.active >= 0 ? CATEGORICAL[t][0] : CATEGORICAL[t][1] } })),
        },
      ],
    }),
    [data],
  );
  return <EChart option={option} height={200} ariaLabel="Daily active return of the fund over the benchmark, in basis points" />;
}

export function LineChart({ data, name, unit, color = 0, height = 200 }: { data: [string, number][]; name: string; unit: string; color?: number; height?: number }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => ({
      tooltip: { trigger: "axis", valueFormatter: (v) => `${Number(v).toFixed(2)} ${unit}` },
      xAxis: { type: "time", ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: "value", name: unit, scale: true, ...axisStyle(t) },
      series: [{ name, type: "line", showSymbol: false, lineStyle: { width: 2 }, color: CATEGORICAL[t][color], data }],
    }),
    [data, name, unit, color],
  );
  return <EChart option={option} height={height} ariaLabel={name} />;
}

/* ---------------------------------------------------------------- TD waterfall */
export function Waterfall({ steps }: { steps: { label: string; bps: number; total?: boolean }[] }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => {
      let run = 0;
      const base: number[] = [];
      const val: { value: number; itemStyle: { color: string } }[] = [];
      for (const s of steps) {
        if (s.total) {
          base.push(Math.min(0, s.bps));
          val.push({ value: Math.abs(s.bps), itemStyle: { color: INK[t].secondary } });
        } else {
          const lo = Math.min(run, run + s.bps);
          base.push(lo);
          val.push({ value: Math.abs(s.bps), itemStyle: { color: s.bps >= 0 ? CATEGORICAL[t][0] : CATEGORICAL[t][1] } });
          run += s.bps;
        }
      }
      return {
        grid: { left: 56, right: 16, top: 16, bottom: 64 },
        tooltip: { trigger: "axis", axisPointer: { type: "shadow" }, formatter: (p: any) => `${p[1].name}: ${tipBps(steps[p[1].dataIndex].bps)}` },
        xAxis: { type: "category", data: steps.map((s) => s.label), ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, interval: 0, width: 90, overflow: "break" } },
        yAxis: { type: "value", name: "bps / yr", ...axisStyle(t) },
        series: [
          { type: "bar", stack: "w", itemStyle: { color: "transparent" }, data: base, silent: true },
          { type: "bar", stack: "w", data: val, barMaxWidth: 36, itemStyle: { borderRadius: 4 } },
        ],
      };
    },
    [steps],
  );
  return <EChart option={option} height={260} ariaLabel="Tracking difference decomposition waterfall in basis points per year" />;
}

/* ---------------------------------------------------------------- Flows */
export function FlowsChart({ flows }: { flows: { date: string; amount_usd: number; is_jump: boolean }[] }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => ({
      legend: { data: ["Subscriptions", "Redemptions"] },
      tooltip: { trigger: "axis", valueFormatter: (v) => usd(Number(v)) },
      xAxis: { type: "time", ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: "value", ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => usd(v, 0) } },
      series: [
        { name: "Subscriptions", type: "bar", barMaxWidth: 3, color: CATEGORICAL[t][0], data: flows.filter((f) => f.amount_usd >= 0).map((f) => [f.date, f.amount_usd]) },
        { name: "Redemptions", type: "bar", barMaxWidth: 3, color: CATEGORICAL[t][1], data: flows.filter((f) => f.amount_usd < 0).map((f) => [f.date, f.amount_usd]) },
      ],
    }),
    [flows],
  );
  return <EChart option={option} height={240} ariaLabel="Daily investor subscriptions and redemptions in US dollars" />;
}

export function CashChart({ cash, bufferBps }: { cash: { date: string; cash_weight: number }[]; bufferBps: number }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => ({
      legend: { data: ["Cash weight", "Buffer target"] },
      tooltip: { trigger: "axis", valueFormatter: (v) => `${Number(v).toFixed(1)} bps` },
      xAxis: { type: "time", ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: "value", name: "bps of NAV", ...axisStyle(t) },
      series: [
        { name: "Cash weight", type: "line", showSymbol: false, lineStyle: { width: 2 }, color: CATEGORICAL[t][0], data: cash.map((c) => [c.date, c.cash_weight * 1e4]) },
        { name: "Buffer target", type: "line", showSymbol: false, lineStyle: { width: 2, type: "dashed" }, color: CATEGORICAL[t][1], data: cash.map((c) => [c.date, bufferBps]) },
      ],
    }),
    [cash, bufferBps],
  );
  return <EChart option={option} height={220} ariaLabel="Cash as basis points of NAV versus the buffer target" />;
}

/* ---------------------------------------------------------------- Bucket bars with 90% CI */
export function BucketBars({ groups, label }: { groups: { key: Record<string, string | null>; cost_bps: number | null; ci90: (number | null)[]; notional: number; orders: number }[]; label: string }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => {
      const cats = groups.map((g) => Object.values(g.key).join(" · ") || "all");
      return {
        grid: { left: 56, right: 16, top: 16, bottom: 40 },
        tooltip: {
          trigger: "item",
          formatter: (p: any) => {
            const g = groups[p.dataIndex];
            return `<b>${cats[p.dataIndex]}</b><br/>${tipBps(g.cost_bps ?? NaN)} (90% CI ${bps(g.ci90[0])} to ${bps(g.ci90[1])})<br/>${usd(g.notional)} · ${g.orders} orders`;
          },
        },
        xAxis: { type: "category", data: cats, ...axisStyle(t), name: label, nameLocation: "middle", nameGap: 26 },
        yAxis: { type: "value", name: "bps", ...axisStyle(t) },
        series: [
          { type: "bar", barMaxWidth: 28, itemStyle: { borderRadius: [4, 4, 0, 0] }, data: groups.map((g) => ({ value: g.cost_bps, itemStyle: { color: costColor(g.cost_bps, 30, t) === "transparent" ? INK[t].muted : CATEGORICAL[t][0] } })) },
          {
            type: "custom",
            silent: true,
            renderItem: (_: any, api: any) => {
              const i = api.value(0);
              const lo = api.coord([i, api.value(1)]);
              const hi = api.coord([i, api.value(2)]);
              const w = 6;
              const s = { stroke: INK[t].primary, lineWidth: 1.5 };
              return { type: "group", children: [
                { type: "line", shape: { x1: lo[0], y1: lo[1], x2: hi[0], y2: hi[1] }, style: s },
                { type: "line", shape: { x1: lo[0] - w, y1: lo[1], x2: lo[0] + w, y2: lo[1] }, style: s },
                { type: "line", shape: { x1: hi[0] - w, y1: hi[1], x2: hi[0] + w, y2: hi[1] }, style: s },
              ] };
            },
            data: groups.map((g, i) => [i, g.ci90[0] ?? 0, g.ci90[1] ?? 0]),
            z: 10,
          } as any,
        ],
      };
    },
    [groups, label],
  );
  return <EChart option={option} height={260} ariaLabel={`Notional-weighted cost by ${label} with 90% confidence intervals`} />;
}

/* ---------------------------------------------------------------- Heatmap */
export function Heatmap({ data }: { data: { x: string[]; y: string[]; cells: { size_bucket: string; auction_bucket: string; cost_bps: number | null; orders: number; notional: number }[] } }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => {
      const vals = data.cells.map((c) => c.cost_bps).filter((v): v is number => v !== null && Number.isFinite(v));
      const m = Math.max(5, ...vals.map((v) => Math.abs(v)));
      return {
        grid: { left: 80, right: 80, top: 16, bottom: 48 },
        tooltip: {
          formatter: (p: any) => {
            const c = data.cells.find((x) => x.auction_bucket === data.x[p.value[0]] && x.size_bucket === data.y[p.value[1]]);
            return c ? `%ADV ${c.size_bucket} · %auction ${c.auction_bucket}<br/>${tipBps(c.cost_bps ?? NaN)} · ${usd(c.notional)} · ${c.orders} orders` : "";
          },
        },
        xAxis: { type: "category", data: data.x, name: "Q / auction volume", nameLocation: "middle", nameGap: 30, ...axisStyle(t), splitLine: { show: false } },
        yAxis: { type: "category", data: data.y, name: "Q / ADV20", ...axisStyle(t), splitLine: { show: false } },
        visualMap: { min: -m, max: m, calculable: false, orient: "vertical", right: 0, top: "middle", itemHeight: 140, inRange: { color: divergingStops(t) }, textStyle: { color: INK[t].muted }, formatter: (v: any) => `${Number(v).toFixed(0)}` },
        series: [
          {
            type: "heatmap",
            data: data.cells.filter((c) => c.cost_bps !== null).map((c) => [data.x.indexOf(c.auction_bucket), data.y.indexOf(c.size_bucket), c.cost_bps]),
            label: { show: true, color: INK[t].primary, fontSize: 10, formatter: (p: any) => bps(p.value[2], 0) },
            itemStyle: { borderColor: INK[t].surface, borderWidth: 2, borderRadius: 4 },
          },
        ],
      };
    },
    [data],
  );
  return <EChart option={option} height={300} ariaLabel="Heatmap of notional-weighted cost by percent of ADV and percent of auction volume" />;
}

/* ---------------------------------------------------------------- Scatter: cost vs Q/auction, sized by notional */
export function CostScatter({ points, xLabel = "Q / auction volume", onPick }: { points: { x: number; y: number; notional: number; ticker: string; side: string; pm_order_id: string }[]; xLabel?: string; onPick?: (id: string) => void }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => {
      const maxN = Math.max(1, ...points.map((p) => p.notional));
      const mk = (side: string) =>
        points.filter((p) => p.side === side && p.x > 0).map((p) => ({ value: [p.x * 100, p.y], name: p.ticker, id: p.pm_order_id, notional: p.notional, symbolSize: 6 + 22 * Math.sqrt(p.notional / maxN) }));
      return {
        legend: { data: ["Buy", "Sell"] },
        tooltip: { trigger: "item", formatter: (p: any) => `<b>${p.data.name}</b> ${p.seriesName}<br/>${xLabel} ${p.value[0].toFixed(3)}%<br/>${tipBps(p.value[1])} · ${usd(p.data.notional)}` },
        xAxis: { type: "log", name: `${xLabel} (%)`, nameLocation: "middle", nameGap: 26, ...axisStyle(t) },
        yAxis: { type: "value", name: "bps", ...axisStyle(t) },
        series: [
          { name: "Buy", type: "scatter", color: BUY(t), itemStyle: { opacity: 0.75, borderColor: INK[t].surface, borderWidth: 1 }, symbolSize: (_: any, p: any) => p.data.symbolSize, data: mk("BUY") },
          { name: "Sell", type: "scatter", color: SELL(t), itemStyle: { opacity: 0.75, borderColor: INK[t].surface, borderWidth: 1 }, symbolSize: (_: any, p: any) => p.data.symbolSize, data: mk("SELL") },
        ],
      };
    },
    [points, xLabel],
  );
  const click = React.useCallback((p: any) => onPick?.(p.data?.id), [onPick]);
  return <EChart option={option} height={320} onClick={onPick ? click : undefined} ariaLabel={`Cost in bps against ${xLabel}, markers sized by notional`} />;
}

/* ---------------------------------------------------------------- Method comparison bars */
export function MethodBars({ methods, field = "cost_bps" }: { methods: { method: string; cost_bps?: number | null; ci90?: (number | null)[]; cost_usd?: number }[]; field?: string }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => ({
      grid: { left: 80, right: 32, top: 8, bottom: 28 },
      tooltip: { trigger: "item", formatter: (p: any) => `${p.name}: ${tipBps(p.value)}<br/>${usd(methods[p.dataIndex].cost_usd)}` },
      yAxis: { type: "category", data: methods.map((m) => m.method), inverse: true, ...axisStyle(t), splitLine: { show: false } },
      xAxis: { type: "value", name: "bps", ...axisStyle(t) },
      series: [{ type: "bar", barMaxWidth: 18, itemStyle: { borderRadius: 4, color: CATEGORICAL[t][0] }, label: { show: true, position: "right", color: INK[t].secondary, formatter: (p: any) => bps(p.value) }, data: methods.map((m) => (m as any)[field] ?? null) }],
    }),
    [methods, field],
  );
  return <EChart option={option} height={Math.max(160, methods.length * 34)} ariaLabel="Notional-weighted cost by execution method" />;
}

/* ---------------------------------------------------------------- Concentration curve */
export function ConcentrationChart({ dates }: { dates: { date: string; curve: [number, number][]; top10_share: number }[] }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => ({
      legend: { show: false },
      tooltip: { trigger: "item", formatter: (p: any) => `${p.seriesName}: top ${(p.value[0] * 100).toFixed(0)}% of orders = ${(p.value[1] * 100).toFixed(1)}% of notional` },
      xAxis: { type: "value", min: 0, max: 1, name: "share of orders (largest first)", nameLocation: "middle", nameGap: 26, ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => `${v * 100}%` } },
      yAxis: { type: "value", min: 0, max: 1, ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => `${v * 100}%` } },
      series: [
        ...dates.map((d) => ({ name: d.date, type: "line" as const, showSymbol: false, lineStyle: { width: 1, opacity: 0.55 }, color: CATEGORICAL[t][0], data: [[0, 0], ...d.curve] })),
        { name: "85% in top 10% (handoff)", type: "scatter", symbolSize: 10, color: CATEGORICAL[t][1], data: [[0.1, 0.85]] },
      ],
    }),
    [dates],
  );
  return <EChart option={option} height={280} ariaLabel="Cumulative notional share by share of rebalance orders for each rebalance date" />;
}

/* ---------------------------------------------------------------- Intraday lineage chart */
export type CostEstimate = { name: string; price: number; shown: boolean };

export function IntradayChart({
  chart,
  fills,
  decision,
  arrival,
  estimates = [],
  range = null,
  onFillClick,
  height = 260,
}: {
  chart: { minutes: [number, number][]; vwap: number; close: number };
  fills: { exec_ts: string; price: number; quantity: number; side: string }[];
  decision?: number | null;
  arrival?: number | null;
  /** Pre-trade cost models: the average fill price each one implies (arrival moved by its estimate); toggled in the legend. */
  estimates?: CostEstimate[];
  /** The 10–90% range of the cost, as prices. */
  range?: { lo: number; hi: number } | null;
  /** Clicking a fill bubble: its index in ``fills``. */
  onFillClick?: (index: number) => void;
  height?: number;
}) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => {
      const toMin = (ts: string) => {
        const d = new Date(ts);
        const ny = new Date(d.toLocaleString("en-US", { timeZone: "America/New_York" }));
        return ny.getHours() * 60 + ny.getMinutes() + ny.getSeconds() / 60 - 570;
      };
      const label = (m: number) => {
        const tot = 570 + m;
        return `${String(Math.floor(tot / 60)).padStart(2, "0")}:${String(Math.floor(tot % 60)).padStart(2, "0")}`;
      };
      const ref = (name: string, v: number | null | undefined, k: number) =>
        v ? { name, type: "line" as const, silent: true, showSymbol: false, color: CATEGORICAL[t][k], lineStyle: { width: 1.5, type: "dashed" as const }, data: [[0, v], [390, v]] } : null;
      const maxQ = Math.max(1, ...fills.map((f) => f.quantity));
      const est = estimates.map((e, k) => ({
        name: `${e.name} est.`,
        type: "line" as const,
        silent: true,
        showSymbol: false,
        color: CATEGORICAL[t][(k + 5) % CATEGORICAL[t].length],
        lineStyle: { width: 1.25, type: [2, 3] as any },
        data: [[0, e.price], [390, e.price]],
      }));
      const band = range
        ? [{
            name: "Cost range 10–90%",
            type: "line" as const,
            data: [],
            color: CATEGORICAL[t][5],
            markArea: { silent: true, itemStyle: { color: CATEGORICAL[t][5], opacity: 0.12 }, data: [[{ yAxis: range.lo }, { yAxis: range.hi }]] as any },
          }]
        : [];
      return {
        legend: { top: 0, type: "scroll", selected: Object.fromEntries(estimates.map((e) => [`${e.name} est.`, e.shown])) },
        tooltip: { trigger: "item", formatter: (p: any) => `${p.seriesName} ${label(p.value[0])}<br/>${Number(p.value[1]).toFixed(4)}${p.value[2] ? ` · ${p.value[2].toLocaleString()} sh` : ""}` },
        xAxis: { type: "value", min: 0, max: 390, ...axisStyle(t), splitLine: { show: false }, axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => label(v) } },
        yAxis: { type: "value", scale: true, ...axisStyle(t) },
        series: [
          // the lines are silent so a fill bubble sitting on one (a fill at the close, at the mid) still takes the hover and click
          { name: "Mid", type: "line", silent: true, showSymbol: false, lineStyle: { width: 2 }, color: INK[t].muted, data: chart.minutes },
          ...[ref("Decision", decision, 6), ref("Arrival", arrival, 2), ref("VWAP", chart.vwap, 3), ref("Close", chart.close, 4)].filter(Boolean) as any[],
          { name: "Fills", type: "scatter", color: fills[0]?.side === "SELL" ? SELL(t) : BUY(t), itemStyle: { borderColor: INK[t].surface, borderWidth: 2 }, symbolSize: (v: any) => 8 + 12 * Math.sqrt(v[2] / maxQ), data: fills.map((f) => [Math.min(390, Math.max(0, toMin(f.exec_ts))), f.price, f.quantity]) },
          ...band,
          ...est,
        ],
      };
    },
    [chart, fills, decision, arrival, estimates, range],
  );
  const click = React.useCallback(
    (p: any) => {
      if (p?.seriesName === "Fills" && typeof p.dataIndex === "number") onFillClick?.(p.dataIndex);
    },
    [onFillClick],
  );
  return (
    <EChart
      option={option}
      height={height}
      onClick={onFillClick ? click : undefined}
      ariaLabel="Intraday mid price with decision, arrival, VWAP, close and fills; click a fill for its history"
    />
  );
}

const nyMinute = (ts: string) => {
  const ny = new Date(new Date(ts).toLocaleString("en-US", { timeZone: "America/New_York" }));
  return ny.getHours() * 60 + ny.getMinutes() + ny.getSeconds() / 60 - 570;
};
const hhmm = (m: number) => {
  const tot = 570 + m;
  return String(Math.floor(tot / 60)).padStart(2, "0") + ":" + String(Math.floor(tot % 60)).padStart(2, "0");
};
const shares = (v: number) => (v >= 1e6 ? (v / 1e6).toFixed(1) + "m" : v >= 1e3 ? (v / 1e3).toFixed(0) + "k" : String(v));

/* ---------------------------------------------------------------- One order: cumulative execution */
export function ExecutionProgress({
  points,
  ordered,
  legs = [],
}: {
  points: { ts: string; cum_qty: number }[];
  ordered: number;
  legs?: { label: string; start: string; end: string }[];
}) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => {
      const pts = points.map((p) => [Math.min(390, Math.max(0, nyMinute(p.ts))), p.cum_qty]);
      return {
        legend: { top: 0 },
        grid: { left: 56, right: 16, top: 32, bottom: 32 },
        tooltip: {
          trigger: "axis",
          formatter: (ps: any) => {
            const p = (ps as any[]).find((x) => x.seriesName === "Executed");
            return p ? hhmm(p.value[0]) + "<br/>" + Math.round(p.value[1]).toLocaleString() + " sh executed (" + ((p.value[1] / ordered) * 100).toFixed(1) + "%)" : "";
          },
        },
        xAxis: { type: "value", min: 0, max: 390, ...axisStyle(t), splitLine: { show: false }, axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => hhmm(v) } },
        yAxis: { type: "value", min: 0, max: Math.max(ordered, ...pts.map((p) => p[1])), ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => shares(v) } },
        series: [
          { name: "Executed", type: "line", step: "end", showSymbol: false, color: CATEGORICAL[t][0], areaStyle: { opacity: 0.12 }, data: [[pts[0]?.[0] ?? 0, 0], ...pts] },
          { name: "Ordered", type: "line", showSymbol: false, color: INK[t].muted, lineStyle: { type: "dashed", width: 1 }, data: [[0, ordered], [390, ordered]] },
          ...legs.map((l, k) => {
            const c = CATEGORICAL[t][(k + 2) % CATEGORICAL[t].length];
            return {
              name: l.label,
              type: "line" as const,
              data: [],
              color: c,
              markArea: { silent: true, itemStyle: { color: c, opacity: 0.08 }, data: [[{ xAxis: Math.max(0, nyMinute(l.start)) }, { xAxis: Math.min(390, nyMinute(l.end)) }]] as any },
            };
          }),
        ],
      };
    },
    [points, ordered, legs],
  );
  return <EChart option={option} height={240} ariaLabel="Cumulative shares executed through the day against the ordered quantity; shaded bands are the trader orders' windows" />;
}

/* ---------------------------------------------------------------- One order: implementation shortfall parts */
export function ShortfallBars({ parts }: { parts: { name: string; bps: number | null; usd: number | null }[] }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => ({
      grid: { left: 96, right: 64, top: 8, bottom: 24 },
      tooltip: {
        trigger: "item",
        formatter: (p: any) => {
          const x = parts[p.dataIndex];
          if (!x) return "";
          const b = x.bps === null ? "—" : (x.bps > 0 ? "+" : "") + x.bps.toFixed(1) + " bps";
          return x.name + "<br/>" + b + (x.usd === null ? "" : " · $" + Math.round(x.usd).toLocaleString());
        },
      },
      xAxis: { type: "value", ...axisStyle(t) },
      yAxis: { type: "category", inverse: true, data: parts.map((p) => p.name), ...axisStyle(t) },
      series: [
        {
          type: "bar",
          barMaxWidth: 16,
          data: parts.map((p) => ({ value: p.bps ?? 0, itemStyle: { color: (p.bps ?? 0) > 0 ? SELL(t) : BUY(t), borderRadius: 3 } })),
          label: { show: true, position: "right", color: INK[t].muted, fontSize: 11, formatter: (p: any) => (p.value > 0 ? "+" : "") + Number(p.value).toFixed(1) },
        },
      ],
    }),
    [parts],
  );
  return <EChart option={option} height={44 + parts.length * 30} ariaLabel="Implementation shortfall by part in bps; positive is a cost" />;
}

/* ---------------------------------------------------------------- Fill probability: calibration */
export function FillCalibration({ bins }: { bins: { lo: number; hi: number; n: number; posted_qty: number; predicted: number | null; realised: number | null }[] }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => {
      const maxQ = Math.max(1, ...bins.map((b) => b.posted_qty));
      return {
        grid: { left: 52, right: 16, top: 16, bottom: 44 },
        tooltip: {
          trigger: "item",
          formatter: (p: any) => {
            const b = bins[p.dataIndex];
            if (!b) return "";
            return `<b>predicted ${b.lo.toFixed(1)}–${b.hi.toFixed(1)}</b><br/>predicted ${((b.predicted ?? 0) * 100).toFixed(1)}% · realised ${((b.realised ?? 0) * 100).toFixed(1)}%<br/>${b.n} postings · ${Math.round(b.posted_qty).toLocaleString()} shares`;
          },
        },
        xAxis: { type: "value", min: 0, max: 1, name: "predicted fill rate", nameLocation: "middle", nameGap: 26, ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => `${Math.round(v * 100)}%` } },
        yAxis: { type: "value", min: 0, max: 1, name: "realised", ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => `${Math.round(v * 100)}%` } },
        series: [
          { type: "scatter", color: CATEGORICAL[t][0], symbolSize: (v: number[]) => 6 + 22 * Math.sqrt((v[2] ?? 0) / maxQ), data: bins.map((b) => [b.predicted, b.realised, b.posted_qty]) },
          { type: "line", silent: true, showSymbol: false, lineStyle: { type: "dashed", width: 1, color: INK[t].muted }, data: [[0, 0], [1, 1]] },
        ],
      };
    },
    [bins],
  );
  return <EChart option={option} height={260} ariaLabel="Predicted versus realised passive fill rate by predicted-probability bin; the dashed diagonal is perfect calibration" />;
}

/* ---------------------------------------------------------------- Fill probability: realised vs predicted by group */
export function FillRateBars({ groups, label }: { groups: { key: string; fill_rate: number | null; pred_fill_rate: number | null; posted_qty: number; postings: number }[]; label: string }) {
  const option = React.useCallback(
    (t: Theme): EChartsOption => ({
      legend: { data: ["Realised", "Predicted"] },
      grid: { left: 52, right: 16, top: 32, bottom: 44 },
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" }, valueFormatter: (v) => `${(Number(v) * 100).toFixed(1)}%` },
      xAxis: { type: "category", data: groups.map((g) => g.key), name: label, nameLocation: "middle", nameGap: 28, ...axisStyle(t) },
      yAxis: { type: "value", min: 0, max: 1, ...axisStyle(t), axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => `${Math.round(v * 100)}%` } },
      series: [
        { name: "Realised", type: "bar", barMaxWidth: 18, color: CATEGORICAL[t][0], itemStyle: { borderRadius: [3, 3, 0, 0] }, data: groups.map((g) => g.fill_rate) },
        { name: "Predicted", type: "bar", barMaxWidth: 18, color: CATEGORICAL[t][1], itemStyle: { borderRadius: [3, 3, 0, 0] }, data: groups.map((g) => g.pred_fill_rate) },
      ],
    }),
    [groups, label],
  );
  return <EChart option={option} height={240} ariaLabel={`Passive fill rate, realised and predicted, by ${label}`} />;
}

/* ---------------------------------------------------------------- Sparkline (SVG, for tiles) */
export function Sparkline({ values, className }: { values: number[]; className?: string }) {
  if (values.length < 2) return <div className={className} />;
  const lo = Math.min(...values);
  const hi = Math.max(...values);
  const pts = values.map((v, i) => `${(i / (values.length - 1)) * 100},${30 - ((v - lo) / (hi - lo || 1)) * 28 - 1}`).join(" ");
  return (
    <svg viewBox="0 0 100 30" preserveAspectRatio="none" className={className} aria-hidden>
      <polyline points={pts} fill="none" stroke="rgb(var(--accent))" strokeWidth={2} vectorEffect="non-scaling-stroke" />
    </svg>
  );
}
