"""Tier B / Tier C data tools for the fill-probability model (docs/fill-probability-data.md).

Runs in the puller's isolated environment (``bmll`` pins NumPy < 2) with the same login as
``puller.py`` (BMLL_KEY_PATH, BMLL_USERNAME, optional BMLL_LAB_ORG_ID / BMLL_KEY_PASSPHRASE).

  discover   what this account can see: tables, the L3/L2/CBBO/Trades Plus schemas, venue
             inventory (L3 start dates), known data issues, and size estimates for a few
             ticker-days. Writes CSV/JSON only (no market data), safe to send to the developer.
  estimate   size a sample plan (CSV: ticker, mic, date) without pulling anything.
  pull       pull L3 for every row of a sample plan to
             <out>/MIC=<mic>/date=<date>/<ticker>.parquet, refusing to start above --max-gb.
             Already-downloaded files are skipped, so an interrupted pull resumes.
  quota      the call quota of every BMLL service on this account and what is left this month
             (``bmll.account.get_quota`` only reports time-series and reference). discover,
             estimate, pull and T2's Trades Plus fetch all use the Data API (``apiv2``).

  uv run python l3_tools.py quota

  uv run python l3_tools.py discover --out ../../lake_staging/bmll_l3/_discovery
  uv run python l3_tools.py estimate --plan fill_l3_plan.csv
  uv run python l3_tools.py pull --plan fill_l3_plan.csv --out ../../lake_staging/bmll_l3 --max-gb 20
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from puller import login

US_MICS = ["XNYS", "XNAS", "ARCX", "BATS", "BATY", "EDGX", "EDGA", "IEXG", "MEMX", "XCIS", "XASE"]
SCHEMA_TABLES = ["l3", "l2", "cbbo", "trades_plus", "trades"]
PROBES = [("AAPL", "XNAS"), ("MSFT", "XNAS"), ("JPM", "XNYS"), ("KO", "XNYS")]


def _save(df: pd.DataFrame, path: Path) -> None:
    df.to_csv(path, index=False)
    print(f"  wrote {path} ({len(df)} rows)", flush=True)


def discover(out: Path, probe_date: date, issues_from: date, issues_to: date) -> None:
    import bmll

    out.mkdir(parents=True, exist_ok=True)
    summary: dict[str, object] = {
        "probe_date": probe_date.isoformat(),
        "sdk": getattr(bmll, "__version__", "?"),
    }
    tables = bmll.data.list_tables()
    _save(tables, out / "list_tables.csv")
    have = set(tables["Table"].astype(str))
    summary["tables"] = sorted(have)
    for t in SCHEMA_TABLES:
        if t not in have:
            print(f"  table {t!r} is not visible to this account", flush=True)
            continue
        _save(bmll.data.describe_table(t), out / f"describe_{t}.csv")
    try:
        _save(bmll.data.get_inventory(mic=US_MICS), out / "inventory_us.csv")
    except Exception as e:  # noqa: BLE001 - report and continue: discovery should collect what it can
        summary["inventory_error"] = repr(e)
    try:
        _save(
            bmll.data.list_known_issues(mic=US_MICS, start_date=issues_from, end_date=issues_to),
            out / "known_issues_us.csv",
        )
    except Exception as e:  # noqa: BLE001
        summary["known_issues_error"] = repr(e)
    est: list[dict[str, object]] = []
    if "l3" in have:
        for ticker, mic in PROBES:
            try:
                r = bmll.data.query("l3", start_date=probe_date, MIC=mic, Ticker=ticker, estimate=True)
                est.append({"ticker": ticker, "mic": mic, "date": probe_date.isoformat(), **dict(r)})
            except Exception as e:  # noqa: BLE001
                est.append({"ticker": ticker, "mic": mic, "date": probe_date.isoformat(), "error": repr(e)})
        pd.DataFrame(est).to_csv(out / "l3_estimates.csv", index=False)
        # 20 rows of one ticker-minute: shows event types and field meanings (a tiny sample)
        try:
            t0 = pd.Timestamp(f"{probe_date} 15:00", tz="America/New_York").tz_convert("UTC")
            ns = int(t0.value)
            head = bmll.data.query(
                "l3",
                start_date=probe_date,
                MIC=PROBES[0][1],
                Ticker=PROBES[0][0],
                start_timestamp=ns,
                end_timestamp=ns + 2_000_000_000,
            )
            head.head(200).to_csv(out / "l3_sample_200_rows.csv", index=False)
            summary["l3_sample_columns"] = list(head.columns)
            for c in head.columns:
                if head[c].dtype == object and head[c].nunique() < 30:
                    summary.setdefault("l3_categoricals", {})[c] = sorted(map(str, head[c].dropna().unique()))  # type: ignore[index]
        except Exception as e:  # noqa: BLE001
            summary["l3_sample_error"] = repr(e)
    summary["l3_estimates"] = est
    (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str))
    print(f"discovery done: send the folder {out} to the developer", flush=True)


# SDK entry points -> the service (and so the quota) they draw on
SERVICE_OF = {
    "bmll.data.* (list_tables, describe_table, get_inventory, list_known_issues, query: "
    "trades_plus for T2, l3, l2, cbbo, trades)": "apiv2  https://api.data.bmlltech.com",
    "bmll.time_series.* (daily analytics, puller --fill / --fill-30m, classified trades)": "time-series",
    "bmll.reference.* (reference listings)": "reference",
}


def quota(out: Path | None) -> None:
    import calendar
    from datetime import datetime, timezone

    from bmll._rest import DEFAULT_SESSION

    now = datetime.now(timezone.utc).date()
    first = now.replace(day=1)
    last = first.replace(day=calendar.monthrange(now.year, now.month)[1])
    q = DEFAULT_SESSION.execute("get", "account", "/quota")
    u = DEFAULT_SESSION.execute(
        "get", "account", "/usage", params={"start_date": first.isoformat(), "end_date": last.isoformat()}
    )
    if out:
        out.mkdir(parents=True, exist_ok=True)
        (out / "quota_raw.json").write_text(json.dumps({"quota": q, "usage": u}, indent=1, default=str))
        print(f"  wrote {out / 'quota_raw.json'}", flush=True)
    quotas = q.get("quota", q) if isinstance(q, dict) else {}
    usage = u.get("usage", u) if isinstance(u, dict) else {}
    print(f"\nBMLL call quota, {first} to {last} (UTC)", flush=True)
    print(f"  {'service':38s} {'tier':14s} {'period':8s} {'limit':>12s} {'remaining':>12s}  used", flush=True)
    for name, spec in sorted(quotas.items()):
        spec = spec if isinstance(spec, dict) else {"limit": spec}
        limit = spec.get("limit")
        hist = usage.get(name) or []
        remaining = hist[-1][1] if hist and isinstance(hist[-1], (list, tuple)) else limit
        used = f"{1 - remaining / limit:.0%}" if isinstance(limit, (int, float)) and limit and remaining is not None else "?"
        flag = "   <-- EXHAUSTED" if remaining is not None and remaining <= 0 else ""
        print(
            f"  {name:38s} {str(spec.get('tierName', '')):14s} {str(spec.get('period', '')):8s} "
            f"{str(limit):>12s} {str(remaining):>12s}  {used}{flag}",
            flush=True,
        )
    if not quotas:
        print(f"  unexpected response shape; raw: {json.dumps(q, default=str)[:2000]}", flush=True)
    print("\nwhich SDK calls draw on which service:", flush=True)
    for calls, svc in SERVICE_OF.items():
        print(f"  {svc:38s} {calls}", flush=True)


def _plan(path: Path) -> pd.DataFrame:
    p = pd.read_csv(path)
    p.columns = [c.lower() for c in p.columns]
    missing = {"ticker", "mic", "date"} - set(p.columns)
    if missing:
        sys.exit(f"{path}: missing columns {sorted(missing)} (need ticker, mic, date)")
    p["date"] = pd.to_datetime(p["date"]).dt.date
    return p


def estimate(plan: Path) -> float:
    import bmll

    p = _plan(plan)
    total_b = total_r = 0
    rows = []
    for (mic, d), g in p.groupby(["mic", "date"]):
        r = bmll.data.query("l3", start_date=d, MIC=mic, Ticker=sorted(g["ticker"]), estimate=True)
        total_b += int(r["estimatedBytes"])
        total_r += int(r["estimatedRows"])
        rows.append({"mic": mic, "date": d, "tickers": len(g), **dict(r)})
        print(f"  {mic} {d}: {len(g)} tickers, {int(r['estimatedBytes']) / 1e9:.2f} GB", flush=True)
    gb = total_b / 1e9
    print(f"plan total: {total_r:,} rows, {gb:.1f} GB", flush=True)
    pd.DataFrame(rows).to_csv(plan.with_name(plan.stem + "_estimate.csv"), index=False)
    return gb


def pull(plan: Path, out: Path, max_gb: float) -> None:
    import bmll

    gb = estimate(plan)
    if gb > max_gb:
        sys.exit(f"plan is {gb:.1f} GB, above --max-gb {max_gb}: shrink the plan or raise the limit")
    p = _plan(plan)
    for k, r in enumerate(p.itertuples(index=False), 1):
        dest = out / f"MIC={r.mic}" / f"date={r.date}" / f"{r.ticker}.parquet"
        if dest.exists() and dest.stat().st_size > 0:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".part.parquet")
        print(f"  [{k}/{len(p)}] {r.ticker} {r.mic} {r.date}", flush=True)
        bmll.data.query(
            "l3", start_date=r.date, MIC=r.mic, Ticker=r.ticker, output_path=tmp, max_wait_seconds=3600
        )
        tmp.rename(dest)
    print(f"pull done: {out}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover")
    d.add_argument("--out", type=Path, required=True)
    d.add_argument("--probe-date", type=date.fromisoformat, default=date(2026, 3, 20))
    d.add_argument("--issues-from", type=date.fromisoformat, default=date(2022, 7, 1))
    d.add_argument("--issues-to", type=date.fromisoformat, default=date(2026, 6, 30))
    e = sub.add_parser("estimate")
    e.add_argument("--plan", type=Path, required=True)
    q = sub.add_parser("pull")
    q.add_argument("--plan", type=Path, required=True)
    q.add_argument("--out", type=Path, required=True)
    q.add_argument("--max-gb", type=float, default=20.0)
    qu = sub.add_parser("quota")
    qu.add_argument("--out", type=Path, help="also save the raw /quota and /usage responses here")
    a = ap.parse_args()
    login()
    from bmll.exceptions import QuotaReachedError

    try:
        if a.cmd == "discover":
            discover(a.out, a.probe_date, a.issues_from, a.issues_to)
        elif a.cmd == "estimate":
            estimate(a.plan)
        elif a.cmd == "quota":
            quota(a.out)
        else:
            pull(a.plan, a.out, a.max_gb)
    except QuotaReachedError:
        sys.exit(
            "BMLL refused the call: this account's quota for the Data API (apiv2, api.data.bmlltech.com) "
            "is used up for the period. Every bmll.data.* call is blocked until it resets or BMLL raises it "
            "(time-series and reference have their own quotas). See `uv run python l3_tools.py quota`."
        )


if __name__ == "__main__":
    main()
