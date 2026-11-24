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
  const models = useJson(["fill-models"], "/fill/models");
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
      <SurfaceCard surface={f.params?.surface} models={models.data} />
      <ValidationCard validation={models.data?.validation} />
    </Card>
  );
}

/** The run's Lab-trained surface (Phase 3) and its ship test, when the run used one. */
function SurfaceCard({ surface, models }: { surface?: string | null; models?: any }) {
  if (!surface) return null;
  const m = (models?.surfaces ?? []).find((x: any) => x.sha256 === surface);
  const ship = m?.ship_test;
  return (
    <div className="border-t border-line p-4">
      <CardHeader
        title="Lab-trained surface (Phase 3)"
        subtitle={`${m?.name ?? "surface"} · ${surface.slice(0, 12)} · ${num(m?.data?.postings_used)} postings, ${m?.data?.tickers?.length ?? "?"} names`}
        className="border-0 px-0"
        right={ship ? <Badge tone={ship.ship ? "good" : "serious"}>{ship.ship ? "Ship test passed" : "Ship test not passed"}</Badge> : undefined}
      />
      {ship?.median_name_ece_60s && (
        <div className="grid grid-cols-3 gap-3">
          <Stat label="By-name ECE 60 s: model" value={<span className="num">{pct(ship.median_name_ece_60s.model, 1)}</span>} sub={`threshold ${pct(ship.threshold, 0)}`} />
          <Stat label="Lookup table" value={<span className="num">{pct(ship.median_name_ece_60s.lookup, 1)}</span>} />
          <Stat label="Phase 1 (corrected)" value={<span className="num">{pct(ship.median_name_ece_60s.phase1, 1)}</span>} />
        </div>
      )}
    </div>
  );
}

/** Phase 4: never-cancelling probe orders replayed in BMLL's simulator against each prediction. */
function ValidationCard({ validation }: { validation?: any }) {
  const [pred, setPred] = React.useState<string>("phase1");
  if (!validation?.summary?.length) return null;
  const preds: string[] = Array.from(new Set((validation.summary as any[]).map((r) => r.predictor)));
  const sel = preds.includes(pred) ? pred : preds[0];
  const bins = (validation.calibration ?? [])
    .filter((r: any) => r.predictor === sel && r.tau_s === 60)
    .map((r: any) => ({ lo: 0, hi: 1, n: r.n, posted_qty: r.n, predicted: r.predicted, realised: r.simulated }));
  const rows = (validation.summary as any[]).filter((r) => r.tau_s === 60);
  return (
    <div className="border-t border-line p-2">
      <CardHeader
        title="Checked against BMLL's simulator (Phase 4)"
        subtitle={`${num(validation.verdict?.probes)} never-cancelling probe orders over ${num(validation.verdict?.ticker_days)} ticker-days, replayed in bmll2.simulation · registered ${String(validation.registered_at ?? "").slice(0, 10)}`}
        className="border-0"
        right={
          <Select aria-label="Predictor" value={sel} onChange={(e) => setPred(e.target.value)}>
            {preds.map((p) => <option key={p} value={p}>{p}</option>)}
          </Select>
        }
      />
      <div className="grid gap-4 xl:grid-cols-2">
        <div className="min-w-0"><FillCalibration bins={bins} /></div>
        <DataTable data={rows} height="auto" columns={valCols} rowKey={(r: any) => `${r.predictor}-${r.tau_s}`} />
      </div>
    </div>
  );
}

const valCols: Col<any>[] = [
  { header: "Predictor (60 s)", accessorKey: "predictor" },
  { header: "Probes", accessorKey: "probes", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Simulated", accessorKey: "simulated_rate", cell: (c) => pct(c.getValue(), 1), meta: { num: true } },
  { header: "Predicted", accessorKey: "predicted_mean", cell: (c) => pct(c.getValue(), 1), meta: { num: true } },
  { header: "Bias", accessorKey: "bias", cell: (c) => pct(c.getValue(), 1), meta: { num: true } },
  { header: "ECE", accessorKey: "ece", cell: (c) => pct(c.getValue(), 1), meta: { num: true } },
];

const cols: Col<any>[] = [
  { header: "Group", accessorKey: "key" },
  { header: "Postings", accessorKey: "postings", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Posted qty", accessorKey: "posted_qty", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Filled qty", accessorKey: "filled_qty", cell: (c) => num(c.getValue()), meta: { num: true } },
  { header: "Fill rate", accessorKey: "fill_rate", cell: (c) => pct(c.getValue(), 1), meta: { num: true } },
  { header: "Predicted", accessorKey: "pred_fill_rate", cell: (c) => pct(c.getValue(), 1), meta: { num: true } },
  { header: "P(full)", accessorKey: "pred_full_rate", cell: (c) => <span className="text-ink-3">{pct(c.getValue(), 1)}</span>, meta: { num: true } },
];
