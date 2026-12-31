"""SIMP command line: ``simp data pull``, ``simp map build``, ``simp run``, ``simp report``, ``simp replay``."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import typer

from simp.logging import configure_logging

app = typer.Typer(help="SIMP - Simulated Investment Manager Platform", no_args_is_help=True)
data_app = typer.Typer(help="Data pulls and the lake", no_args_is_help=True)
map_app = typer.Typer(help="PERMNO -> BMLL identifier map", no_args_is_help=True)
db_app = typer.Typer(help="Database", no_args_is_help=True)
lab_app = typer.Typer(help="BMLL Data Lab job specs", no_args_is_help=True)
app.add_typer(data_app, name="data")
app.add_typer(map_app, name="map")
app.add_typer(db_app, name="db")
app.add_typer(lab_app, name="lab")


def _echo(obj: Any) -> None:
    typer.echo(json.dumps(obj, indent=2, default=str))


@app.callback()
def _init() -> None:
    configure_logging()


# ------------------------------------------------------------------ db
@db_app.command("upgrade")
def db_upgrade() -> None:
    """Apply Alembic migrations and seed reference data."""
    from alembic import command
    from alembic.config import Config

    from simp.db.seed import seed_reference

    cfg = Config(str(Path(__file__).parents[2] / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(__file__).parents[2] / "migrations"))
    command.upgrade(cfg, "head")
    seed_reference()
    typer.echo("database at head; reference data seeded")


# ------------------------------------------------------------------ data
@data_app.command("pull")
def data_pull(
    source: str = typer.Option(None, help="synthetic | live (default: SIMP_DATA_SOURCE)"),
    seed: int = typer.Option(None, help="synthetic generator seed"),
    start: str = "2022-03-01",
    end: str = "2026-07-31",
    crsp_only: bool = typer.Option(
        False, help="live: pull CRSP from WRDS only (step 1, before the BMLL puller)"
    ),
    reuse_crsp: bool = typer.Option(
        False, help="live: reuse the last CRSP pull instead of querying WRDS again"
    ),
) -> None:
    """Pull CRSP (WRDS) + BMLL into the lake, build derived datasets, pin a snapshot."""
    from datetime import date

    from simp.data.lake.store import Lake
    from simp.data.pull import pull_live, pull_synthetic
    from simp.db.seed import seed_reference, seed_reviews
    from simp.settings import get_settings

    s = get_settings()
    src = source or s.data_source
    t = time.time()
    lake = Lake()
    if src == "live" and crsp_only:
        from simp.data.pull import pull_crsp_only

        _echo(
            {
                "crsp_rows": pull_crsp_only(lake, date.fromisoformat(start), date.fromisoformat(end)),
                "next": "simp data export-isins, then run the BMLL puller",
            }
        )
        return
    snap = (
        pull_synthetic(lake, seed or s.synthetic_seed)
        if src == "synthetic"
        else pull_live(lake, date.fromisoformat(start), date.fromisoformat(end), reuse_crsp=reuse_crsp)
    )
    seed_reference()
    res = seed_reviews(snap)
    _echo({"snapshot": snap, "source": src, "seconds": round(time.time() - t, 1), **res})


@data_app.command("register-bmll")
def register_bmll(
    directory: Path,
    only: list[str] = typer.Option(
        None, "--only", help="register just these datasets, e.g. trades_plus_minute"
    ),
) -> None:
    """Register Parquet written by the isolated BMLL puller (contracts checked, manifests written)."""
    import polars as pl

    from simp.data.lake.store import Lake

    lake = Lake()
    for ds in (
        "reference_listing",
        "daily_analytics",
        "classified_trades",
        "auction_imbalance",
        "trades_plus_minute",
        "fill_behaviour",
        "book_30m",
    ):
        if only and ds not in only:
            continue
        p = directory / f"{ds}.parquet"
        if not p.exists():
            typer.echo(f"skip {ds}: {p} not found")
            continue
        from simp.data.lake.contracts import CONTRACTS, conform

        df = conform(pl.read_parquet(p), CONTRACTS[("bmll", ds)])
        dcol = None if ds == "reference_listing" else "Date"
        m = lake.write(
            "bmll",
            ds,
            df,
            date_col=dcol,
            query_args={"staged_from": str(directory)},
            sdk_version="bmll",
            data_label="BMLL",
        )
        typer.echo(f"{ds}: {m.row_count} rows, manifest {m.content_hash()[:12]}")


def t2_needs(run_id: str) -> Any:
    """(date, permno) of a run's intraday orders, with the BMLL @SIP ticker to query Trades Plus by."""
    from simp.data.lake.store import Lake
    from simp.data.pull import _latest
    from simp.data.t2_bars import resolve_needs, run_pairs

    pairs = run_pairs(run_id)
    if not pairs.height:
        raise typer.BadParameter(f"run {run_id} has no intraday (algo / high-touch) orders")
    lake = Lake()
    smap, ref = _latest(lake, "derived", "security_map"), _latest(lake, "bmll", "reference_listing")
    if smap is None or ref is None:
        raise typer.BadParameter("no live snapshot in the lake: run `simp data pull --source live` first")
    return resolve_needs(pairs, smap, ref, _latest(lake, "crsp", "stksecurityinfohist")).sort(
        "date", "ticker"
    )


@data_app.command("export-t2-needs")
def export_t2_needs(run: str, out: Path = typer.Option(Path("t2_needs.csv"))) -> None:
    """Write the (date, ticker) pairs a run's intraday orders traded, for the BMLL puller's
    Trades Plus stage (`puller.py --t2-needs`). Run a T1 backtest first, then export from it."""
    import polars as pl

    df = t2_needs(run)
    missing = df.filter(pl.col("ticker").is_null() | pl.col("sip_listing_id").is_null())
    df.drop_nulls(["ticker", "sip_listing_id"]).write_csv(out)
    typer.echo(
        f"wrote {out}: {df.height - missing.height} (date, ticker) pairs over {df['date'].n_unique()} sessions"
        + (
            f"; {missing.height} without an @SIP listing (T2 falls back to daily for them)"
            if missing.height
            else ""
        )
    )


@data_app.command("register-fill-surface")
def register_fill_surface(path: Path) -> None:
    """Register a Lab-trained fill-probability surface (notebook 03's simp_fill_model.zip, or the Parquet)."""
    from simp.data.fill_surface import register
    from simp.data.lake.store import Lake

    lake = Lake()
    sha = register(path, lake.root)
    typer.echo(
        f"fill surface {sha[:12]} registered ({sha}); runs with fill.model = surface use the latest one"
    )


@data_app.command("register-fill-validation")
def register_fill_validation(path: Path) -> None:
    """Register notebook 04's simulator validation (simp_fill_validation.zip); the TCA fill panel shows it."""
    from simp.data.fill_surface import register_validation
    from simp.data.lake.store import Lake

    sha = register_validation(path, Lake().root)
    typer.echo(f"fill validation {sha[:12]} registered")


@data_app.command("register-tca-models")
def register_tca_models(path: Path) -> None:
    """Register pre-trade cost models (research/tca_model notebook 03 writes one *.joblib per model in
    research/tca_model/models); the TCA panel compares every registered model with the realised cost."""
    from simp.analytics.tca_models import register
    from simp.data.lake.store import Lake

    for sha in register(path, Lake().root):
        typer.echo(f"registered {sha[:12]}")
    typer.echo("listed by: simp data tca-models")


@data_app.command("tca-models")
def tca_models() -> None:
    """The pre-trade cost models the TCA panel uses: SIMP's T1 formula and the newest of each registered name."""
    from simp.analytics.tca_models import model_cards
    from simp.data.lake.store import Lake

    for c in model_cards(Lake().root):
        s = (c.get("scores") or {}).get("later days") or {}
        typer.echo(
            f"{c['name']:22s} {c.get('kind', ''):9s} {str(c['sha256'])[:12]:14s} "
            f"R2 {s.get('R2', float('nan')):.3f}  MAE {s.get('MAE', float('nan')):.2f}  {c.get('description', '')}"
        )


@data_app.command("fill-surfaces")
def fill_surfaces() -> None:
    """List the registered fill-probability surfaces (latest last)."""
    from simp.data.fill_surface import registered
    from simp.data.lake.store import Lake

    for m in registered(Lake().root):
        card = m.get("model_card") or {}
        typer.echo(
            f"{m['sha256'][:12]}  {m['registered_at'][:19]}  {m['rows']:>8} rows  inputs={','.join(m['inputs'])}"
            f"  {card.get('name', '')}"
        )


@data_app.command("tca-dataset")
def tca_dataset(
    targets: Path = typer.Option(
        None, help="simp_tca_target.zip from research/tca_model notebook 01 (omit: features only)"
    ),
    out: Path = typer.Option(Path("tca_dataset.parquet")),
    snapshot: str = typer.Option(None, help="lake snapshot (default: the latest)"),
) -> None:
    """Join the start-to-close features with the Lab's slippage target into one regression table
    (docs/tca-regression.md). Without --targets, writes the features for every name, day and start bucket."""
    import polars as pl

    from simp.data import stc_features as sf
    from simp.data.lake.store import Lake
    from simp.runs.orchestrator import latest_snapshot

    lake = Lake()
    snap = snapshot or latest_snapshot()
    try:
        feats = sf.features(lake, snap)
    except LookupError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e
    if targets is None:
        df = feats
    else:
        df = sf.dataset(sf.read_targets(targets), feats)
    df.write_parquet(out)
    typer.echo(f"wrote {out}: {df.height:,} rows, {len(df.columns)} columns (snapshot {snap[:12]})")
    if targets is not None:
        ok = df.filter(pl.col("has_stc_history"))
        typer.echo(
            f"  {ok.height:,} rows with start-to-close history; {df.height - ok.height:,} without "
            f"(day not in the 30-minute data, or fewer than {sf.MIN_DAYS} sessions before it)"
        )
        if ok.height:
            s = ok.select(
                pl.col("is_bps").mean().alias("mean"),
                pl.col("is_bps").std().alias("std"),
                pl.col("pct_adv30").median().alias("pct_adv30_median"),
            ).row(0, named=True)
            typer.echo(
                f"  is_bps mean {s['mean']:.2f}, sd {s['std']:.2f}; median quantity/ADV30 {s['pct_adv30_median']:.4f}"
            )
    else:
        n = feats.filter(pl.col("hist_stc_vol_bps").is_not_null())
        if n.height:
            typer.echo(f"  start-to-close history from {n['date'].min()} to {n['date'].max()}")


@data_app.command("verify-lake")
def verify_lake() -> None:
    """Check that every file each snapshot needs is present and unchanged. Run after copying the lake."""
    from simp.data.lake.store import Lake

    snapshots, files, bad = Lake().check_files()
    for rel in bad:
        typer.echo(f"missing or changed: {rel}")
    if snapshots == 0 or bad:
        typer.echo(f"lake check FAILED: {snapshots} snapshots, {len(bad)} of {files} files bad")
        raise typer.Exit(1)
    typer.echo(f"lake check passed: {snapshots} snapshots, {files} files")


@data_app.command("export-isins")
def export_isins(out: Path = typer.Option(Path("isins.csv"))) -> None:
    """Write the ISINs (US + CUSIP9 + check digit) of every CRSP security in the last CRSP pull,
    for the BMLL puller's reference lookup. One row per (permno, ticker, ISIN, primary exchange):
    foreign issuers' ISINs are not US + CUSIP, so the puller looks those names up by ticker and
    needs every ticker, and it pulls the listing on each venue CRSP names as primary (Linde moved
    NYSE -> Nasdaq in Nov 2023; BMLL's reference only flags its current primary)."""
    import polars as pl

    from simp.data.lake.store import Lake
    from simp.data.mapping.isin import isin_from_cusip9

    lake = Lake()
    m = lake.latest_manifest("crsp", "stksecurityinfohist")
    if m is None:
        raise typer.BadParameter(
            "no CRSP pull in the lake: run `simp data pull --source live --crsp-only` first"
        )
    from simp.data.mapping.isin import cusip9_of

    si = pl.read_parquet([str(lake.root / f) for f in m["files"]])
    rows = []
    cols = ("permno", "ticker", "cusip9", "cusip", "primaryexch", "secinfostartdt", "secinfoenddt")
    for p, t, c9, c8, x, d0, d1 in si.select(*cols).iter_rows():
        c = cusip9_of(c9, c8)
        if c:
            rows.append(
                {
                    "permno": p,
                    "ticker": t,
                    "isin": isin_from_cusip9(c),
                    "primaryexch": x,
                    "valid_from": d0,
                    "valid_to": d1,
                }
            )
    df = pl.DataFrame(rows).unique(maintain_order=True)
    df.write_csv(out)
    typer.echo(f"wrote {out} ({df.height} rows, {df['isin'].n_unique()} ISINs)")


@data_app.command("register-vendor-tr")
def register_vendor_tr(csv: Path, source: str = "SP500_TR") -> None:
    """Register the official S&P 500 Total Return series (benchmark b): CSV with caldt,tr_return."""
    import polars as pl

    from simp.data.lake.contracts import CONTRACTS, conform
    from simp.data.lake.store import Lake

    df = pl.read_csv(csv, try_parse_dates=True).with_columns(pl.lit(source).alias("source"))
    df = conform(df, CONTRACTS[("vendor", "sp500_tr")])
    m = Lake().write(
        "vendor",
        "sp500_tr",
        df,
        date_col="caldt",
        query_args={"file": str(csv)},
        sdk_version="vendor",
        data_label="VENDOR",
    )
    typer.echo(f"sp500_tr: {m.row_count} rows, manifest {m.content_hash()[:12]}")


@data_app.command("pull-13f")
def data_pull_13f(
    cik: int = typer.Option(..., help="the manager's SEC CIK (e.g. 1067983)"),
    name: str = typer.Option(..., help="short name for the output file, e.g. berkshire"),
    start: str = typer.Option(None, help="first filing date to keep (YYYY-MM-DD)"),
    end: str = typer.Option(None, help="last filing date to keep (YYYY-MM-DD)"),
    out: str = typer.Option(None, help="output CSV (default: <lake>/books/<name>_13f.csv)"),
    from_dir: str = typer.Option(None, help="read filings.json + <accession>.xml saved earlier, no network"),
    snapshot: str = typer.Option(None, help="lake snapshot whose CRSP CUSIPs map holdings (default: latest)"),
) -> None:
    """13F holdings from SEC EDGAR -> a model-portfolio file for a `file` PM book.

    Needs SIMP_SEC_USER_AGENT ("Your Name your-contact") unless --from-dir is given."""
    from datetime import date

    from simp.data.thirteenf import CusipMap, import_13f, write_book_file
    from simp.settings import get_settings

    res = import_13f(
        cik,
        CusipMap.from_lake(snapshot),
        start=date.fromisoformat(start) if start else None,
        end=date.fromisoformat(end) if end else None,
        from_dir=Path(from_dir) if from_dir else None,
    )
    path = Path(out) if out else Path(get_settings().lake_root) / "books" / f"{name}_13f.csv"
    write_book_file(res, path)
    for f in res.filings:
        typer.echo(
            f"{f['filing_date']} (period {f['report_period']}): {f['mapped']}/{f['holdings']} holdings mapped, "
            f"{f['mapped_value_share']:.1%} of value"
        )
    typer.echo(f"skipped: {res.skipped}")
    typer.echo(f"wrote {len(res.rows)} rows to {path}; use it as a book: source: file, file: {path.name}")


@data_app.command("manifests")
def data_manifests() -> None:
    from simp.data.lake.store import Lake

    _echo(
        [
            {k: m[k] for k in ("source", "dataset", "row_count", "data_label", "pulled_at", "manifest_hash")}
            for m in Lake().manifests()
        ]
    )


@data_app.command("check-wrds")
def check_wrds() -> None:
    """Connect to WRDS and verify every CIZ table's columns against the lake contracts."""
    from simp.data.crsp.wrds_loader import TABLES, WrdsClient

    w = WrdsClient()
    first, last = w.release_range()
    typer.echo(f"WRDS release covers {first}..{last}")
    for ds in TABLES:
        w.check_schema(ds)
        typer.echo(f"  {ds}: columns match contract")


# ------------------------------------------------------------------ mapping
@map_app.command("report")
def map_report(snapshot: str = typer.Option(None)) -> None:
    import polars as pl

    from simp.data.lake.store import Lake
    from simp.runs.orchestrator import latest_snapshot

    lake = Lake()
    snap = snapshot or latest_snapshot()
    sm = lake.read(snap, "derived", "security_map")
    q = pl.read_parquet(lake.root / "derived" / "security_map" / "review_queue.parquet")
    _echo(
        {
            "snapshot": snap,
            "rows": sm.height,
            "by_method": dict(sm.group_by("method").len().iter_rows()),
            "review_queue": q.with_columns(pl.all().cast(pl.Utf8)).to_dicts(),
        }
    )


@map_app.command("build")
def map_build() -> None:
    """Rebuild the map from the latest raw pulls and export bmll_identifier_mapping.csv for the notebook."""
    import polars as pl

    from simp.data.lake.store import Lake
    from simp.runs.orchestrator import latest_snapshot

    lake = Lake()
    snap = latest_snapshot()
    sm = lake.read(snap, "derived", "security_map")
    out = lake.root / "exports" / "bmll_identifier_mapping.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    sm.select(
        "permno",
        pl.col("listing_id").alias("bmll_id"),
        "valid_from",
        "valid_to",
        "isin",
        "ticker",
        "opol",
        "method",
    ).write_csv(out)
    typer.echo(f"wrote {out} ({sm.height} rows)")


# ------------------------------------------------------------------ runs
def _parse_sets(sets: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for s in sets:
        k, _, v = s.partition("=")
        try:
            val: Any = json.loads(v)
        except json.JSONDecodeError:
            val = v
        cur = out
        parts = k.split(".")
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = val
    return out


@app.command("run")
def run_cmd(
    preset: str = typer.Option(
        "index_t1_flows", help="handoff_replay | index_t1_flows | index_t0_effective | phase1_generator"
    ),
    config: Path = typer.Option(None, help="JSON run config"),
    set_: list[str] = typer.Option(
        [], "--set", help="override, e.g. --set execution_model=T0 --set flows.sigma_bps=25"
    ),
    wait: bool = typer.Option(True, help="run in this process and wait"),
) -> None:
    """Submit (and by default execute) a run."""
    from simp.config.run_config import PRESETS, RunConfig
    from simp.runs.orchestrator import _merge, execute, submit

    base: dict[str, Any] = json.loads(config.read_text()) if config else dict(PRESETS[preset])
    cfg = RunConfig.model_validate(_merge(base, _parse_sets(set_)))
    rid = submit(cfg, "cli", enqueue=not wait)
    typer.echo(f"run {rid} submitted (config {cfg.config_hash()[:12]})")
    if wait:
        t = time.time()
        oh = execute(rid)
        typer.echo(f"run {rid} DONE in {time.time() - t:.1f}s, output hash {oh}")


@app.command("report")
def report_cmd(run_id: str) -> None:
    """Print a run's fund and TCA summary."""
    from sqlalchemy import select

    from simp.db import schema as S
    from simp.db.session import get_engine

    with get_engine().connect() as c:
        r = c.execute(select(S.run).where(S.run.c.run_id == run_id)).mappings().one()
    s = r["summary"] or {}
    _echo(
        {
            "run_id": run_id,
            "status": r["status"],
            "data": s.get("data_label"),
            "fund": s.get("fund"),
            "tca": s.get("tca"),
            "audit": s.get("audit"),
            "error": r["error"],
        }
    )


@app.command("replay")
def replay_cmd(run_id: str) -> None:
    """Re-run a run's exact config + snapshot and check the output hash matches."""
    from sqlalchemy import select

    from simp.config.run_config import RunConfig
    from simp.db import schema as S
    from simp.db.session import get_engine
    from simp.runs.orchestrator import execute, submit

    with get_engine().connect() as c:
        r = c.execute(select(S.run).where(S.run.c.run_id == run_id)).mappings().one()
    cfg = RunConfig.model_validate(r["config"])
    rid = submit(cfg.model_copy(update={"label": f"replay of {run_id}"}), "replay", enqueue=False)
    oh = execute(rid)
    ok = oh == r["output_hash"]
    typer.echo(f"replay {rid}: {'MATCH' if ok else 'MISMATCH'} ({oh[:16]} vs {str(r['output_hash'])[:16]})")
    raise typer.Exit(0 if ok else 1)


@app.command("study")
def study_cmd(
    kind: str = typer.Argument(
        ..., help="counterfactual_chain | dividend_rule | exclusions | cost_params | flow_regime | fill_model"
    ),
    preset: str = "index_t1_flows",
) -> None:
    """Submit a counterfactual chain or sensitivity study (runs go to the worker queue)."""
    from simp.config.run_config import preset as mk
    from simp.runs.orchestrator import submit_study

    sid, runs = submit_study(kind, mk(preset), "cli")
    _echo({"study_id": sid, "runs": runs})


# ------------------------------------------------------------------ lab
@lab_app.command("t3-job")
def lab_t3(run_id: str, top: int = 50) -> None:
    """Write a Data Lab job spec for T3 (bmll2.simulation) validation of a run's largest orders."""
    from sqlalchemy import text

    from simp.db.session import get_engine

    with get_engine().connect() as c:
        rows = (
            c.execute(
                text(
                    "select pm_order_id, date, permno, side, filled_qty, exec_notional from tca_order where run_id=:r "
                    "order by exec_notional desc limit :n"
                ),
                {"r": run_id, "n": top},
            )
            .mappings()
            .all()
        )
    spec = {
        "kind": "t3_simulation",
        "run_id": run_id,
        "models": ["AlmgrenChrissModel", "KylesLambdaModel"],
        "exchange": "PriceTimeExchange",
        "actors": ["HistoricalActor", "HistoricalAuctionActor"],
        "orders": [dict(r) for r in rows],
    }
    p = Path(f"t3_job_{run_id}.json")
    p.write_text(json.dumps(spec, indent=1, default=str))
    typer.echo(f"wrote {p}: submit inside the Data Lab with bmll.compute.create_job")


@lab_app.command("fill-sample-plan")
def lab_fill_sample_plan(
    names: int = typer.Option(48, help="names, split evenly over 4 tick-size x ADV strata"),
    days: int = typer.Option(24, help="sessions: rebalance days, high-volatility days, then ordinary ones"),
    start: str = typer.Option("2025-07-01"),
    end: str = typer.Option("2026-06-30"),
    run: str = typer.Option(None, help="take the names this run traded most first"),
    out: Path = typer.Option(Path("fill_l3_plan.csv")),
) -> None:
    """Write the stratified (ticker, mic, date) plan for the L3 pull (docs/fill-probability-data.md, B3)."""
    from datetime import date

    from simp.data.fill_sample import sample_plan
    from simp.data.lake.store import Lake
    from simp.data.market import load_market
    from simp.runs.orchestrator import latest_snapshot

    lake = Lake()
    snap = latest_snapshot()
    md = load_market(snap, str(lake.root))
    traded: dict[int, float] = {}
    if run:
        from sqlalchemy import text

        from simp.db.session import get_engine

        with get_engine().connect() as c:
            for p, n in c.execute(
                text("select permno, sum(exec_notional) from tca_order where run_id=:r group by permno"),
                {"r": run},
            ):
                traded[int(p)] = float(n or 0)
    plan = sample_plan(
        md,
        lake.read(snap, "derived", "security_map"),
        date.fromisoformat(start),
        date.fromisoformat(end),
        names,
        days,
        traded,
    )
    plan.write_csv(out)
    import polars as pl

    by = (
        plan.group_by("stratum").agg(pl.col("permno").n_unique().alias("plan_n")).sort("stratum")
        if plan.height
        else plan
    )
    typer.echo(
        f"wrote {out}: {plan.height} ticker-days, {plan['permno'].n_unique() if plan.height else 0} names, "
        f"{plan['date'].n_unique() if plan.height else 0} sessions ({md.data_label} snapshot {snap[:12]})"
    )
    for r in by.iter_rows(named=True):
        typer.echo(f"  {r['stratum']}: {r['plan_n']} names")
    typer.echo("next: connectors/bmll_puller -> uv run python l3_tools.py estimate --plan <this file>")


@lab_app.command("tca-plan")
def lab_tca_plan(
    names: int = typer.Option(
        0, help="0 = every name with start-to-close history; else this many (4 strata)"
    ),
    days: int = typer.Option(0, help="0 = every eligible session of each name; else this many per name"),
    start: str = typer.Option("", help="default: the first session with start-to-close history"),
    end: str = typer.Option("", help="default: the snapshot's last session"),
    out: Path = typer.Option(Path("tca_l3_plan.csv")),
) -> None:
    """Write the plan for the Lab target notebook (research/tca_model/01_tca_target_from_l3_fast_v2.ipynb;
    docs/tca-regression.md): one row per ticker-day with start-to-close history, each with its FIGI,
    BMLL ticker, ADV30 and venue share. By default every name on every such day."""
    from datetime import date

    import polars as pl

    from simp.data.lake.store import Lake
    from simp.data.market import load_market
    from simp.data.stc_features import features, lab_plan
    from simp.runs.orchestrator import latest_snapshot

    lake = Lake()
    snap = latest_snapshot()
    md = load_market(snap, str(lake.root))
    feats = features(lake, snap)
    eligible = feats.filter((pl.col("bucket") == 1) & pl.col("hist_stc_vol_bps").is_not_null()).select(
        "permno", "date"
    )
    first = eligible["date"].min()
    if not isinstance(first, date):
        raise typer.BadParameter("no session has start-to-close history yet (pull the 30-minute data first)")
    d0 = date.fromisoformat(start) if start else first
    d1 = date.fromisoformat(end) if end else md.sessions[-1]
    try:
        vshare = lake.read(snap, "derived", "venue_share")
    except Exception:  # noqa: BLE001 - older snapshot: the notebook falls back to its default
        vshare = None
    plan = lab_plan(
        md,
        lake.read(snap, "derived", "security_map"),
        d0,
        d1,
        names or None,
        days or None,
        eligible,
        vshare,
        lake.read(snap, "bmll", "reference_listing"),
    )
    plan.write_csv(out)
    n = plan.height
    typer.echo(
        f"wrote {out}: {n} ticker-days, {plan['permno'].n_unique() if n else 0} names, "
        f"{plan['date'].n_unique() if n else 0} sessions {d0} to {d1} ({md.data_label} snapshot {snap[:12]}); "
        f"without FIGI {int(plan['figi'].is_null().sum()) if n else 0}, without venue share "
        f"{int(plan['venue_share'].is_null().sum()) if n else 0}; Lab time ~{n / 702 * 10 / 2 / 60:.1f} h "
        "with 16 workers"
    )
    typer.echo(
        "next: upload it with research/tca_model/01_tca_target_from_l3_fast_v2.ipynb to the BMLL Data Lab"
    )


# ------------------------------------------------------------------ services
@app.command("api")
def api_cmd(host: str = "0.0.0.0", port: int = 8000, reload: bool = False) -> None:  # noqa: S104
    import uvicorn

    uvicorn.run("simp.api.app:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    app()
