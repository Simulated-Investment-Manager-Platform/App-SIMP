"use client";

import { useQuery } from "@tanstack/react-query";
import { Check, ChevronLeft, ChevronRight, Play, XCircle } from "lucide-react";
import { useRouter } from "next/navigation";
import * as React from "react";
import { toast } from "sonner";

import { MovingBorderButton } from "@/components/aceternity";
import { Button, Card, Empty, ErrorBox, Field, Input, Select, Skeleton } from "@/components/ui";
import { getJson, sendJson } from "@/lib/api/client";
import { cn } from "@/lib/cn";
import { useAccess } from "@/lib/hooks";

const STEPS = ["Fund", "Window", "Timing rule", "Flows", "Desk policy", "Execution model", "Review"] as const;

export default function NewRun() {
  const router = useRouter();
  const access = useAccess();
  const presets = useQuery({ queryKey: ["presets"], queryFn: () => getJson("/presets") });
  const funds = useQuery({ queryKey: ["funds"], queryFn: () => getJson("/funds") });
  const costModels = useQuery({ queryKey: ["cost-models"], queryFn: () => getJson<any>("/tca/cost-models") });
  const [step, setStep] = React.useState(0);
  const [cfg, setCfg] = React.useState<any>(null);
  const [busy, setBusy] = React.useState(false);
  React.useEffect(() => {
    if (presets.data && !cfg) setCfg(presets.data.presets.index_t1_flows);
  }, [presets.data, cfg]);
  const check = useQuery({ queryKey: ["check", cfg], enabled: !!cfg && step === STEPS.length - 1, queryFn: () => sendJson("POST", "/runs/check", cfg) });
  if (access.ready && !access.canEdit)
    return <Empty title="Starting runs needs an account" detail="Everyone can browse the finished runs. Only team members can start new ones." action="Browse runs" href="/runs" />;
  if (!cfg || !presets.data) return <Skeleton className="h-96" />;
  const set = (path: string, v: any) =>
    setCfg((c: any) => {
      const n = structuredClone(c);
      const ks = path.split(".");
      let o = n;
      for (const k of ks.slice(0, -1)) o = o[k];
      o[ks[ks.length - 1]] = v;
      return n;
    });
  const submit = async () => {
    setBusy(true);
    try {
      const r = await sendJson("POST", "/runs", cfg);
      toast.success(`Run ${r.run_id.slice(0, 12)} queued`);
      router.push(`/runs/${r.run_id}`);
    } catch (e: any) {
      toast.error(e.message);
      setBusy(false);
    }
  };
  return (
    <div className="mx-auto max-w-4xl space-y-4">
      <div>
        <h1 className="text-xl font-semibold">New run</h1>
        <p className="text-sm text-ink-2">Fund → window → timing rule → flows preset → desk policy → execution model → review. A data-availability check runs before submit.</p>
      </div>
      <div className="flex flex-wrap gap-2">
        {Object.entries(presets.data.presets).map(([k, v]: any) => (
          <Button key={k} size="sm" variant={cfg.name === v.name ? "primary" : "default"} onClick={() => setCfg(structuredClone(v))}>
            {v.name}
          </Button>
        ))}
      </div>
      <ol className="flex flex-wrap gap-1">
        {STEPS.map((s, i) => (
          <li key={s}>
            <button onClick={() => setStep(i)} className={cn("flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs", i === step ? "border-accent bg-accent/15 text-ink" : i < step ? "border-line text-ink-2" : "border-line text-ink-3")}>
              <span className="num">{i + 1}</span> {s}
            </button>
          </li>
        ))}
      </ol>
      <Card className="p-5">
        {step === 0 && (
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Fund">
              <Select
                className="h-9 w-full"
                value={cfg.fund_id}
                onChange={(e) => {
                  const f = (funds.data ?? []).find((x: any) => x.fund_id === e.target.value);
                  set("fund_id", e.target.value);
                  const strat =
                    f?.strategy_type === "SYNTHETIC" ? "synthetic_generator" : f?.strategy_type === "ACTIVE" ? (e.target.value === "MULTI_PM" ? "multi_book" : "active_book") : "index_replication";
                  set("strategy", strat);
                  if (strat === "active_book") set("books", structuredClone(presets.data.presets.active_momentum.books));
                  else if (strat === "multi_book") set("books", structuredClone(presets.data.presets.multi_pm_platform.books));
                  else set("books", []);
                }}
              >
                {(funds.data ?? []).map((f: any) => <option key={f.fund_id} value={f.fund_id}>{f.name}</option>)}
              </Select>
            </Field>
            <Field label="Run name"><Input value={cfg.name} onChange={(e) => set("name", e.target.value)} /></Field>
            <Field label="Strategy" hint="index fund, Phase 1 order generator, one PM book, or several PM books on one desk">
              <Select className="h-9 w-full" value={cfg.strategy} onChange={(e) => set("strategy", e.target.value)}>
                <option value="index_replication">index_replication</option>
                <option value="synthetic_generator">synthetic_generator</option>
                <option value="active_book">active_book</option>
                <option value="multi_book">multi_book</option>
              </Select>
            </Field>
            <Field label="Seed" hint="PCG64 per (seed, component, date)"><Input type="number" value={cfg.seed} onChange={(e) => set("seed", Number(e.target.value))} /></Field>
            <Field label="Initial AUM ($)"><Input type="number" value={cfg.initial_aum} onChange={(e) => set("initial_aum", Number(e.target.value))} /></Field>
            <Field label="Management fee (bps / yr)"><Input type="number" step="0.5" value={cfg.fee_bps} onChange={(e) => set("fee_bps", Number(e.target.value))} /></Field>
            {(cfg.strategy === "active_book" || cfg.strategy === "multi_book") && <BooksEditor books={cfg.books ?? []} onChange={(b) => set("books", b)} />}
          </div>
        )}
        {step === 1 && (
          <div className="grid gap-4 sm:grid-cols-3">
            <Field label="Bootstrap" hint="Seed capital and initial basket"><Input type="date" value={cfg.window.bootstrap} onChange={(e) => set("window.bootstrap", e.target.value)} /></Field>
            <Field label="Start"><Input type="date" value={cfg.window.start} onChange={(e) => set("window.start", e.target.value)} /></Field>
            <Field label="End"><Input type="date" value={cfg.window.end} onChange={(e) => set("window.end", e.target.value)} /></Field>
          </div>
        )}
        {step === 2 && (
          <div className="grid gap-4 sm:grid-cols-3">
            <Field label="Rule" hint="EFFECTIVE_DATE trades the third-Friday closing auction; HANDOFF decides Monday, fills Tuesday">
              <Select className="h-9 w-full" value={cfg.timing.rule} onChange={(e) => set("timing.rule", e.target.value)}>
                <option value="EFFECTIVE_DATE">EFFECTIVE_DATE</option>
                <option value="HANDOFF">HANDOFF</option>
              </Select>
            </Field>
            <Field label="Decision offset (sessions before effective)"><Input type="number" min={1} max={20} value={cfg.timing.decision_offset_sessions} onChange={(e) => set("timing.decision_offset_sessions", Number(e.target.value))} /></Field>
            <Field label="Initial execution offset (sessions)"><Input type="number" min={0} max={5} value={cfg.timing.initial_execution_offset} onChange={(e) => set("timing.initial_execution_offset", Number(e.target.value))} /></Field>
            <Field label="Benchmark">
              <Select className="h-9 w-full" value={cfg.benchmark} onChange={(e) => set("benchmark", e.target.value)}>
                <option value="CRSP_VWRETD">(a) CRSP cap-weighted with dividends</option>
                <option value="SP500_TR">(b) official S&P 500 TR</option>
              </Select>
            </Field>
            <Field label="Exclusion policy">
              <Select className="h-9 w-full" value={cfg.exclusion_policy} onChange={(e) => set("exclusion_policy", e.target.value)}>
                <option value="exclude_securities">exclude_securities</option>
                <option value="keep_securities">keep_securities</option>
              </Select>
            </Field>
            <Field label="Provisional dividend rule">
              <Select className="h-9 w-full" value={String(cfg.provisional_dividends)} onChange={(e) => set("provisional_dividends", e.target.value === "true")}>
                <option value="true">on</option>
                <option value="false">off</option>
              </Select>
            </Field>
          </div>
        )}
        {step === 3 && (
          <div className="grid gap-4 sm:grid-cols-3">
            <Field label="Preset">
              <Select className="h-9 w-full" value={cfg.flows.preset} onChange={(e) => {
                const p = e.target.value;
                if (p === "none") set("flows", { ...cfg.flows, preset: "none", enabled: false, cash_sweep: false, cash_buffer_bps: 0 });
                else if (p === "notebook_seeded") set("flows", { ...cfg.flows, preset: p, enabled: true, cash_sweep: true, sigma_bps: 0.5, jump_prob: 0, phi: 0, cash_buffer_bps: 10 });
                else set("flows", { ...cfg.flows, preset: p, enabled: true, cash_sweep: true, sigma_bps: 10, jump_prob: 0.005, phi: 0.3, cash_buffer_bps: 10 });
              }}>
                <option value="default">default (σ 10 bps, jumps)</option>
                <option value="notebook_seeded">notebook seeded_flows (σ 0.5 bps)</option>
                <option value="custom">custom</option>
                <option value="none">none (handoff)</option>
              </Select>
            </Field>
            {(["mu_bps", "sigma_bps", "phi", "nu", "jump_prob", "jump_min_bps", "jump_max_bps", "cash_buffer_bps", "min_ticket_usd", "min_ticket_nav_bps"] as const).map((k) => (
              <Field key={k} label={k}><Input type="number" step="any" value={cfg.flows[k]} onChange={(e) => { set(`flows.${k}`, Number(e.target.value)); set("flows.preset", "custom"); }} /></Field>
            ))}
            <Field label="Netting of flow vs rebalance orders">
              <Select className="h-9 w-full" value={String(cfg.flows.netting)} onChange={(e) => set("flows.netting", e.target.value === "true")}><option value="true">on</option><option value="false">off</option></Select>
            </Field>
          </div>
        )}
        {step === 4 && (
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Desk policy" hint="YAML rules table; edit in Settings">
              <Select className="h-9 w-full" value={cfg.desk_policy} onChange={(e) => set("desk_policy", e.target.value)}>
                {presets.data.desk_policies.map((p: string) => <option key={p}>{p}</option>)}
              </Select>
            </Field>
            <Field label="MOC share of expected auction volume (override)" hint="blank = policy (5%); sensitivity sweeps 2–10%">
              <Input type="number" step="0.01" value={cfg.cost.moc_auction_share ?? ""} onChange={(e) => set("cost.moc_auction_share", e.target.value === "" ? null : Number(e.target.value))} />
            </Field>
            <Field label="Broker execution quality" hint="uniform: brokers differ only in commission (every earlier run); profiles: each broker's impact, spread, auction, passive and dark-pool quality (docs/desk-strategies.md)">
              <Select className="h-9 w-full" value={cfg.broker_quality ?? "uniform"} onChange={(e) => set("broker_quality", e.target.value)}>
                <option value="uniform">uniform</option>
                <option value="profiles">profiles</option>
              </Select>
            </Field>
          </div>
        )}
        {step === 5 && (
          <div className="space-y-4">
            <div className="grid gap-2 sm:grid-cols-4">
              {[["T0", "Close proxy, zero cost (handoff baseline)"], ["T1", "Daily BMLL data + impact models"], ["T2", "Tick replay against interval prints"], ["T3", "bmll2.simulation (Data Lab only)"]].map(([m, d]) => (
                <button key={m} onClick={() => { set("execution_model", m); if (m === "T0" && cfg.fill) set("fill.model", "always"); if (m !== "T1" && m !== "T2" && cfg.cost?.model === "learned") set("cost.model", "formula"); }} className={cn("rounded-lg border p-3 text-left", cfg.execution_model === m ? "border-accent bg-accent/10" : "border-line hover:border-ink-3")}>
                  <div className="text-sm font-semibold">{m}</div>
                  <div className="mt-1 text-xs text-ink-2">{d}</div>
                </button>
              ))}
            </div>
            {cfg.fill && cfg.execution_model !== "T0" && (
              <div className="space-y-3 rounded-lg border border-line p-3">
                <div>
                  <div className="text-sm font-semibold">Probability of fill</div>
                  <div className="text-xs text-ink-2">How passive child orders fill in continuous trading (T1/T2). &ldquo;Always&rdquo; keeps the original behaviour, where every passive order fills.</div>
                </div>
                <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                  {[
                    ["always", "Always fill", "Every passive posting fills at once (no fill uncertainty)"],
                    ["bmll_empirical", "BMLL empirical", "BMLL's daily 60 s FillProbability by side and level"],
                    ["queue", "Queue model", "Queue depletion calibrated to BMLL; adds size, horizon and time of day"],
                    ["surface", "Lab-trained surface", "Phase 3 model trained on BMLL L3 in the Data Lab (latest registered surface)"],
                  ].map(([m, l, d]) => (
                    <button key={m} onClick={() => set("fill.model", m)} className={cn("rounded-lg border p-3 text-left", cfg.fill.model === m ? "border-accent bg-accent/10" : "border-line hover:border-ink-3")}>
                      <div className="text-sm font-semibold">{l}</div>
                      <div className="mt-1 text-xs text-ink-2">{d}</div>
                    </button>
                  ))}
                </div>
                {cfg.fill.model !== "always" && (
                  <div className="grid gap-4 sm:grid-cols-4">
                    <Field label="Passive share" hint="share of lit slices posted passively first">
                      <Input type="number" step="0.05" min={0} max={1} value={cfg.fill.passive_share} onChange={(e) => set("fill.passive_share", Number(e.target.value))} />
                    </Field>
                    <Field label="Book level" hint="1 = join the near touch">
                      <Select className="h-9 w-full" value={cfg.fill.level} onChange={(e) => set("fill.level", Number(e.target.value))}>
                        {[1, 2, 3, 4, 5].map((l) => <option key={l} value={l}>{l}</option>)}
                      </Select>
                    </Field>
                    <Field label="Horizon (s)" hint="rest before cleanup; 60 s = BMLL's horizon">
                      <Input type="number" step="10" min={1} max={1800} value={cfg.fill.horizon_s} onChange={(e) => set("fill.horizon_s", Number(e.target.value))} />
                    </Field>
                    <Field label="Unfilled quantity" hint="cross the spread, or leave it to expire">
                      <Select className="h-9 w-full" value={cfg.fill.unfilled} onChange={(e) => set("fill.unfilled", e.target.value)}>
                        <option value="cross">cross</option>
                        <option value="expire">expire</option>
                      </Select>
                    </Field>
                  </div>
                )}
              </div>
            )}
            {(cfg.execution_model === "T1" || cfg.execution_model === "T2") && (
              <CostModelPicker
                mode={cfg.execution_model}
                cost={cfg.cost}
                models={((costModels.data?.models ?? []) as any[]).filter((m) => m.name !== "simp_t1" && (m.role ?? "estimate") === "estimate")}
                set={set}
              />
            )}
            <div className="grid gap-4 sm:grid-cols-3">
              {(["Y", "kappa", "beta", "lam", "auction_cap", "t2_interval_cap"] as const).map((k) => (
                <Field key={k} label={k}><Input type="number" step="any" value={cfg.cost[k]} onChange={(e) => set(`cost.${k}`, Number(e.target.value))} /></Field>
              ))}
            </div>
          </div>
        )}
        {step === 6 && (
          <div className="grid gap-4 md:grid-cols-2">
            <div>
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-ink-2">Data-availability check</h3>
              {check.isLoading && <Skeleton className="h-40" />}
              {check.error && <ErrorBox error={check.error} />}
              <ul className="space-y-2">
                {(check.data?.checks ?? []).map((c: any) => (
                  <li key={c.name} className="flex items-start gap-2 text-sm">
                    {c.ok ? <Check className="mt-0.5 h-4 w-4 text-good" /> : <XCircle className="mt-0.5 h-4 w-4 text-critical" />}
                    <div>
                      <div className="font-medium">{c.name}</div>
                      <div className="text-xs text-ink-2">{c.detail}</div>
                      {c.fix && <div className="text-xs text-accent">Fix: {c.fix}</div>}
                    </div>
                  </li>
                ))}
              </ul>
            </div>
            <div>
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-ink-2">Config</h3>
              <pre className="max-h-[420px] overflow-auto rounded-md border border-line bg-raised p-3 font-mono text-[11px] text-ink-2">{JSON.stringify(cfg, null, 2)}</pre>
            </div>
          </div>
        )}
      </Card>
      <div className="flex items-center justify-between">
        <Button disabled={step === 0} onClick={() => setStep(step - 1)}><ChevronLeft className="h-4 w-4" /> Back</Button>
        {step < STEPS.length - 1 ? (
          <Button onClick={() => setStep(step + 1)}>Next <ChevronRight className="h-4 w-4" /></Button>
        ) : (
          <MovingBorderButton onClick={submit} disabled={busy || !check.data?.ok} data-testid="submit-run">
            <Play className="h-4 w-4" /> Run simulation
          </MovingBorderButton>
        )}
      </div>
    </div>
  );
}

/** PM books as JSON (BookConfig in backend/simp/config/run_config.py); applied when it parses. */
function BooksEditor({ books, onChange }: { books: any[]; onChange: (b: any[]) => void }) {
  const [text, setText] = React.useState(() => JSON.stringify(books, null, 2));
  const [err, setErr] = React.useState<string | null>(null);
  React.useEffect(() => setText(JSON.stringify(books, null, 2)), [books]);
  return (
    <div className="sm:col-span-2">
      <Field
        label="PM books"
        hint="source: index | file | signal (reversal, momentum, low_vol, high_52w, low_beta) · construction: tilt | top | long_short · sector_neutral · gross_long / gross_short · instruction, urgency, alpha_half_life_days · aum_share (multi_book, sums to 1)"
      >
        <textarea
          className="h-56 w-full rounded-md border border-line bg-raised p-2 font-mono text-[11px] text-ink"
          value={text}
          onChange={(e) => setText(e.target.value)}
          onBlur={() => {
            try {
              const v = JSON.parse(text);
              if (!Array.isArray(v)) throw new Error("books must be a JSON list");
              setErr(null);
              onChange(v);
            } catch (e: any) {
              setErr(e.message);
            }
          }}
        />
      </Field>
      {err && <div className="mt-1 text-xs text-critical">{err}</div>}
    </div>
  );
}

/** What continuous orders are charged: SIMP's formula, or a learned pre-trade cost model (docs/tca-regression.md).
 *  T1 charges the model's cost as the order's cost; T2 (hybrid) adds its cost beyond the half-spread to crossing
 *  slices on top of the real minute prices. */
function CostModelPicker({ mode, cost, models, set }: { mode: string; cost: any; models: any[]; set: (path: string, v: any) => void }) {
  const t2 = mode === "T2";
  const learned = cost?.model === "learned";
  const pick = models.find((m) => m.name === cost?.learned);
  const sorted = [...models].sort((a, b) => (a.scores?.["later days"]?.MAE ?? 1e9) - (b.scores?.["later days"]?.MAE ?? 1e9));
  return (
    <div className="space-y-3 rounded-lg border border-line p-3">
      <div>
        <div className="text-sm font-semibold">Cost model</div>
        <div className="text-xs text-ink-2">
          {t2
            ? "T2 prices continuous orders (TWAP, VWAP, POV, IS, high touch) at the real minute mid and charges crossing slices the half-spread, nothing for size. A learned model adds its expected cost beyond the half-spread (walking deeper into the book) to those slices."
            : "What T1 charges continuous orders (TWAP, VWAP, POV, IS, high touch)."}{" "}
          Auction, principal and internal-cross orders keep their own models.
        </div>
      </div>
      <div className="grid gap-2 sm:grid-cols-2">
        {[
          t2
            ? ["formula", "Plain replay", "Real minute prices and half-spread only (T2 as before)"]
            : ["formula", "SIMP formula", "½ spread + Y·σ·√(Q/ADV): the impact parameters below"],
          [
            "learned",
            t2 ? "Replay + learned depth" : "Learned model",
            t2
              ? "Real minute prices, plus a model trained on 14M replayed orders for the cost beyond the touch; pinned when the run is submitted"
              : "A model trained on 14M replayed orders and registered in the lake; pinned when the run is submitted",
          ],
        ].map(([m, l, d]) => (
          <button
            key={m}
            disabled={m === "learned" && models.length === 0}
            onClick={() => set("cost.model", m)}
            className={cn("rounded-lg border p-3 text-left disabled:opacity-50", (cost?.model ?? "formula") === m ? "border-accent bg-accent/10" : "border-line hover:border-ink-3")}
          >
            <div className="text-sm font-semibold">{l}</div>
            <div className="mt-1 text-xs text-ink-2">{m === "learned" && models.length === 0 ? "None registered: simp data register-tca-models" : d}</div>
          </button>
        ))}
      </div>
      {learned && (
        <div className="grid gap-4 sm:grid-cols-3">
          <Field label="Model" hint="newest registration of this name; Lab R² later days / unseen names">
            <Select className="h-9 w-full" value={cost.learned} onChange={(e) => set("cost.learned", e.target.value)}>
              {sorted.map((m) => {
                const s = m.scores ?? {};
                const any = isDaily(m) ? " · any date" : " · from 2026-03-16";
                const mono = m.monotone_in_size === false ? " · not always rising with size" : "";
                return (
                  <option key={m.name} value={m.name}>
                    {`${m.name} — R² ${(s["later days"]?.R2 ?? NaN).toFixed(2)} / ${(s["unseen names"]?.R2 ?? NaN).toFixed(2)}${any}${mono}`}
                  </option>
                );
              })}
            </Select>
          </Field>
          <Field label="Also charge T1's impact" hint="the models learned from replays without market-impact feedback, so they understate big orders">
            <label className="flex h-9 items-center gap-2 text-sm">
              <input type="checkbox" checked={!!cost.learned_add_t1_impact} onChange={(e) => set("cost.learned_add_t1_impact", e.target.checked)} />
              add Y·σ·√(Q/ADV) on top
            </label>
          </Field>
          <div className="text-xs text-ink-2">
            {pick?.description}
            {pick && !isDaily(pick) && (
              <div className="mt-1 text-warn">
                Reads the 30-minute history: orders before 2026-03-16 {t2 ? "stay plain replay" : "are charged the formula"} (flagged COST_MODEL_FALLBACK).
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function isDaily(m: any): boolean {
  return m.inputs === "daily" || m.needs_history === false || String(m.name).endsWith("_daily");
}
