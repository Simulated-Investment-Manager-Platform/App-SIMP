"use client";

import Link from "next/link";
import * as React from "react";

import { type Col, DataTable } from "@/components/DataTable";
import { Badge, Card, CardHeader } from "@/components/ui";
import { bps, num, pct, usd } from "@/lib/format";

/** PM books (docs/pm-books.md): each book against the S&P 500, its paper portfolio, the cost split
 * that explains the gap, sector attribution and how the shared desk traded it. */
export function BooksPanel({ books, runId }: { books: any; runId?: string }) {
  const list: any[] = books?.books ?? [];
  const [sel, setSel] = React.useState<string | null>(null);
  if (!list.length) return null;
  const cur = list.find((b) => b.book_id === sel) ?? list[0];
  const perf: Col<any>[] = [
    { header: "Book", accessorKey: "book_id" },
    { header: "Return", accessorFn: (b) => b.performance.annual_return, cell: (c) => pct(c.getValue()), meta: { num: true } },
    { header: "S&P", accessorFn: (b) => b.performance.benchmark_annual_return, cell: (c) => pct(c.getValue()), meta: { num: true } },
    { header: "Active (bps)", accessorFn: (b) => b.performance.active_return_bps, cell: (c) => bps(c.getValue(), 0), meta: { num: true } },
    { header: "TE (bps)", accessorFn: (b) => b.performance.te_bps, cell: (c) => bps(c.getValue(), 0), meta: { num: true } },
    { header: "IR", accessorFn: (b) => b.performance.information_ratio, cell: (c) => num(c.getValue(), 2), meta: { num: true } },
    { header: "Paper return", accessorFn: (b) => b.implementation.paper_annual_return, cell: (c) => pct(c.getValue()), meta: { num: true } },
    { header: "Paper gap (bps/yr)", accessorFn: (b) => b.implementation.gap_bps_pa, cell: (c) => bps(c.getValue(), 0), meta: { num: true } },
    { header: "Turnover (x/yr)", accessorFn: (b) => b.performance.turnover_pa, cell: (c) => num(c.getValue(), 1), meta: { num: true } },
    { header: "Gross / net", accessorFn: (b) => `${num(b.performance.avg_gross_exposure, 2)} / ${num(b.performance.avg_net_exposure, 2)}` },
  ];
  const im = cur.implementation ?? {};
  const at = cur.attribution ?? {};
  return (
    <Card>
      <CardHeader
        title="PM books"
        subtitle={`Against ${books.benchmark}. Paper = the same decisions filled at decision prices with no costs.`}
        right={runId ? <Link href={`/runs/${runId}/books?book=${cur.book_id}`} className="text-xs font-medium text-accent hover:underline">Open {cur.book_id}: decisions and P&amp;L →</Link> : undefined}
      />
      <div className="space-y-4 p-4">
        <DataTable data={list} columns={perf} height="auto" onRowClick={(b) => setSel(b.book_id)} rowKey={(b) => b.book_id} />
        <div className="flex flex-wrap items-center gap-2 text-xs text-ink-2">
          <span className="font-semibold text-ink">{cur.book_id}</span>
          {Object.entries(cur.meta?.flags ?? {}).map(([k, v]) => (
            <Badge key={k} tone="warn">{`${k} ${v}`}</Badge>
          ))}
          <span>borrow {bps(cur.performance.borrow_bps_pa, 1)} bps/yr · fees {bps(cur.performance.fees_bps_pa, 1)} bps/yr · explicit costs {bps(cur.performance.explicit_costs_bps_pa, 1)} bps/yr</span>
          {cur.crossed_with_other_books_usd > 0 && <span>· crossed with other books {usd(cur.crossed_with_other_books_usd)} ({pct(cur.crossed_share_of_traded, 1)} of traded)</span>}
        </div>
        {im.available && (
          <div className="grid grid-cols-2 gap-2 text-xs md:grid-cols-6">
            {[
              ["Paper gap", im.gap_bps_pa],
              ["Delay", im.delay_bps_pa],
              ["Execution", im.execution_bps_pa],
              ["Explicit", im.explicit_bps_pa],
              ["Missed trades", im.missed_trades_bps_pa],
              ["Other", im.other_bps_pa],
            ].map(([l, v]) => (
              <div key={l as string} className="rounded-md border border-line p-2">
                <div className="text-[10px] uppercase text-ink-3">{l}</div>
                <div className="num text-sm">{bps(v, 1)} bps/yr</div>
              </div>
            ))}
          </div>
        )}
        {at.available && (
          <div>
            <div className="mb-1 text-xs text-ink-2">
              Sector attribution ({at.method}): allocation {bps(at.allocation_bps, 0)} bps · selection {bps(at.selection_bps, 0)} bps · holdings active{" "}
              {bps(at.holdings_active_bps_pa, 0)} bps/yr{at.sectors_known ? "" : " · this snapshot has no SIC codes: re-pull CRSP for sectors"}
            </div>
            <DataTable
              data={at.by_sector}
              height="auto"
              rowKey={(r: any) => r.sector}
              columns={[
                { header: "Sector", accessorKey: "name" },
                { header: "Active weight", accessorKey: "avg_active_weight", cell: (c) => pct(c.getValue(), 2), meta: { num: true } },
                { header: "Allocation (bps)", accessorKey: "allocation_bps", cell: (c) => bps(c.getValue(), 1), meta: { num: true } },
                { header: "Selection (bps)", accessorKey: "selection_bps", cell: (c) => bps(c.getValue(), 1), meta: { num: true } },
                { header: "Total (bps)", accessorKey: "total_bps", cell: (c) => bps(c.getValue(), 1), meta: { num: true } },
              ]}
            />
          </div>
        )}
        {Object.keys(cur.desk_mix ?? {}).length > 0 && (
          <div className="text-xs text-ink-2">
            Desk mix (share of traded notional):{" "}
            {Object.entries(cur.desk_mix).map(([k, v]: any) => `${k} ${pct(v, 1)}`).join(" · ")}
          </div>
        )}
      </div>
    </Card>
  );
}
