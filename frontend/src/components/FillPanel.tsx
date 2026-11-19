"use client";

import * as React from "react";

import { FillCalibration, FillRateBars } from "@/components/charts";
import { type Col, DataTable } from "@/components/DataTable";
import { Badge, Card, CardHeader, Empty, ErrorBox, Select, Skeleton, Stat } from "@/components/ui";
import { useJson } from "@/lib/hooks";
import { bps, num, pct } from "@/lib/format";

const CUTS = [
  ["by_half_hour", "Time of day"],
  ["by_venue", "Venue"],
  ["by_level", "Level"],
  ["by_size", "Size"],
  ["by_strategy", "Strategy"],
  ["by_broker", "Broker"],
] as const;

/** Probability of fill (docs/fill-probability.md): passive postings, fill rate realised vs predicted, cost of non-fills. */
export function FillPanel({ runId }: { runId: string }) {
  const q = useJson(["tca-fill", runId], `/runs/${runId}/tca/fill`);
  const [cut, setCut] = React.useState<(typeof CUTS)[number][0]>("by_half_hour");
  if (q.error) return <ErrorBox error={q.error} />;
  if (q.isLoading) return <Skeleton className="h-40" />;
  const f = q.data;
  if (!f?.available) {
    return (
      <Card>
        <CardHeader title="Probability of fill" subtitle="Passive child orders: how often they filled, against the fill model's prediction" />
        <Empty
          title={f?.model === "always" || !f?.model ? "No fill model in this run" : "No passive postings"}
          detail={`${f?.reason ?? ""}. Pick a fill model (BMLL empirical or queue) under New run → Execution model, or run the Probability of fill study.`}
          action="New run"
          href="/runs/new"
        />
      </Card>
    );
  }
  const t = f.total ?? {};
  const c = f.costs ?? {};
  const groups = (f[cut] ?? []) as any[];
  return (
    <Card>
      <CardHeader
        title="Probability of fill"
        subtitle={`Model ${f.model} · passive postings in continuous trading · fills ${f.params?.unfilled === "expire" ? "left to expire" : "crossed"} after ${num(f.params?.horizon_s)} s when not filled`}
        right={f.fallback_share > 0.01 ? <Badge tone="serious">{pct(f.fallback_share, 1)} of posted qty on priors (no BMLL fill data)</Badge> : undefined}
      />
      <div className="grid grid-cols-2 gap-3 p-4 lg:grid-cols-6">
        <Stat label="Passive fill rate" value={<span className="num">{pct(t.fill_rate, 1)}</span>} sub={`predicted ${pct(t.pred_fill_rate, 1)} · by shares`} />
        <Stat label="Postings" value={<span className="num">{num(t.postings)}</span>} sub={`${num(t.posted_qty)} shares posted · ${pct(t.full_fill_share, 0)} filled in full`} />
        <Stat label="Non-fill cost" value={<span className="num">{bps(c.nonfill_cost_bps, 2)} bps</span>} sub="cleanup vs missed limit, of executed $" hint={f.nonfill_note ?? "Crossing the spread after a passive order missed, priced against the limit it missed"} />
        <Stat label="Spread capture" value={<span className="num">{bps(c.spread_capture_bps, 2)} bps</span>} sub="passive fills vs mid at fill, of executed $" hint="Negative when fills come as the price moves through the order (adverse selection)" />
        <Stat label="Passive markout 60 s" value={<span className="num">{bps(c.passive_markout_60s_bps, 2)} bps</span>} sub="mid move after passive fills" />
        <Stat label="Cleanup quantity" value={<span className="num">{num(c.cleanup_qty)}</span>} sub={`${num(c.orders)} orders with fill-model postings`} />
      </div>
      <div className="grid gap-4 border-t border-line p-2 xl:grid-cols-2">
        <div className="min-w-0">
          <CardHeader title="Calibration" subtitle={f.calibration_note} className="border-0" />
          <FillCalibration bins={f.calibration ?? []} />
        </div>
        <div className="min-w-0">
          <CardHeader
            title="Fill rate by group"
            subtitle="Realised vs predicted share of posted quantity"
            className="border-0"
            right={
              <Select aria-label="Group fill rate by" value={cut} onChange={(e) => setCut(e.target.value as (typeof CUTS)[number][0])}>
                {CUTS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
              </Select>
            }
          />
          <FillRateBars groups={groups} label={CUTS.find(([v]) => v === cut)?.[1] ?? ""} />
        </div>
      </div>
      <DataTable data={groups} height="auto" className="rounded-none border-x-0 border-b-0" columns={cols} rowKey={(r: any) => r.key} />
    </Card>
  );
}

const cols: Col<any>[] = [
  { header: "Group", accessorKey: "key" },
  { header: "Postings", accessorKey: "postings", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Posted qty", accessorKey: "posted_qty", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Filled qty", accessorKey: "filled_qty", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Fill rate", accessorKey: "fill_rate", cell: (c) => pct(c.getValue(), 1), meta: { num: true } },
  { header: "Predicted", accessorKey: "pred_fill_rate", cell: (c) => pct(c.getValue(), 1), meta: { num: true } },
  { header: "P(full)", accessorKey: "pred_full_rate", cell: (c) => <span className="text-ink-3">{pct(c.getValue(), 1)}</span>, meta: { num: true } },
];
