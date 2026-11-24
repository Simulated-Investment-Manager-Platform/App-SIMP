import json, sys

cells = []
def md(s): cells.append({"cell_type": "markdown", "metadata": {}, "source": s.strip("\n")})
def code(s): cells.append({"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": s.strip("\n")})

md(r'''
# SIMP fill probability: Data Lab discovery (notebook 01)

Run this **inside the BMLL Data Lab**: upload it, then **Run → Run All Cells**. It finds out how the Lab gives
access to Level 3 data and to the simulator, so that notebook 02 can build and package the
fill-probability dataset in the Lab. You then download only the packaged result.

It makes **no Data API calls** (`bmll.data.*`, the service whose quota ran out) and downloads no
market data. Everything comes from what is installed in the Lab:

| Section | Finds |
|---|---|
| 1. Environment | Python, `bmll2` version, CPUs, memory, disk (can the Lab hold an L3 day?) |
| 2. `bmll2` API | every public function and class, with signatures and docstrings |
| 3. Data access | the functions that load market data (L3, trades) and their parameters |
| 4. Simulator | `bmll2.simulation` classes and methods (exchange, actors, models) |
| 5. One-ticker probe | loads 1 ticker-day of L3 **only if** the loader can filter by ticker (otherwise skipped) |
| 6. Examples | BMLL example notebooks and docs in the Lab that use these functions |
| 7. Summary | one zip to download |

A failing step is recorded and the notebook carries on. When it finishes, download
**`simp_lab_discovery.zip`** (file browser on the left: right-click → Download) and send it over.

Section 6 searches your Lab home folder and the installed packages for notebooks and docs that mention
`bmll2`. If you have private notebooks there that you don't want shared, set `SCAN_HOME = False`.
''')

code(r'''
# ---- settings
from datetime import date

PROBE_DATE = date(2026, 3, 20)      # a quarterly rebalance Friday
PROBE_MIC, PROBE_TICKER = "XNAS", "AAPL"
TRY_PROBE = True                     # section 5: only runs if a loader takes a ticker filter
SAVE_SAMPLES = False                 # True: also save 200 probe rows (vendor data) in the zip
SCAN_HOME = True                     # section 6: search the Lab home folder for example notebooks
''')

code(r'''
# ---- helpers: every step is recorded, none stops the notebook
import importlib, inspect, json, os, pkgutil, platform, re, shutil, sys, time, traceback
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

OUT = Path("simp_lab_discovery")
OUT.mkdir(exist_ok=True)
CHECKS: list[dict] = []
FOUND: dict[str, object] = {}


def record(name, ok, detail):
    CHECKS.append({"step": name, "ok": ok, "detail": str(detail)[:3000]})
    print(("OK    " if ok else "FAIL  ") + name + ": " + str(detail)[:500])


class step:
    """``with step("name") as s:`` records OK (with ``s.detail``) or the exception, and carries on."""

    def __init__(self, name):
        self.name, self.detail = name, "done"

    def __enter__(self):
        return self

    def __exit__(self, et, e, tb):
        if et is None:
            record(self.name, True, self.detail)
        else:
            record(self.name, False, f"{et.__name__}: {e}")
            with open(OUT / "errors.log", "a") as f:
                f.write(f"--- {self.name}\n{''.join(traceback.format_exception(et, e, tb))}\n")
        return True


def save(df, name):
    df.to_csv(OUT / name, index=False)
    print(f"   wrote {OUT / name} ({len(df)} rows)")
''')

md("## 1. Environment")
code(r'''
ENV = {}
with step("environment") as s:
    ENV = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cwd": str(Path.cwd()),
        "home": str(Path.home()),
        "cpus": os.cpu_count(),
        "disk_free_gb": round(shutil.disk_usage(".").free / 1e9, 1),
        "bmll_env_vars": sorted(k for k in os.environ if "BMLL" in k.upper()),  # names only, never values
    }
    try:
        ENV["memory_gb"] = round(int(open("/proc/meminfo").read().split()[1]) / 1e6, 1)
    except Exception:
        ENV["memory_gb"] = None
    for pkg in ("bmll2", "bmll", "polars", "pyarrow", "pandas", "numpy", "lightgbm", "sklearn", "xgboost"):
        try:
            m = importlib.import_module(pkg)
            ENV[pkg] = getattr(m, "__version__", "installed")
        except Exception as e:
            ENV[pkg] = f"missing ({type(e).__name__})"
    s.detail = ENV
''')

md("## 2. `bmll2` API (introspection only)")
code(r'''
def walk(mod, rows, seen, depth, max_depth, methods):
    """Public functions / classes (and optionally methods) of a package, with signatures and docstrings."""
    if mod.__name__ in seen:
        return
    seen.add(mod.__name__)
    root = mod.__name__.split(".")[0]
    for name, obj in sorted(vars(mod).items()):
        if name.startswith("_"):
            continue
        kind = ("module" if inspect.ismodule(obj) else "class" if inspect.isclass(obj)
                else "function" if callable(obj) else None)
        if kind is None or kind == "module":
            continue
        if not str(getattr(obj, "__module__", "")).startswith(root):
            continue  # re-exports of pandas, numpy, ...
        try:
            sig = str(inspect.signature(obj))
        except (TypeError, ValueError):
            sig = ""
        rows.append({"module": mod.__name__, "name": name, "kind": kind, "signature": sig,
                     "doc": (inspect.getdoc(obj) or "")[:8000]})
        if kind == "class" and methods:
            for mname, m in inspect.getmembers(obj, callable):
                if mname.startswith("_") and mname != "__init__":
                    continue
                try:
                    msig = str(inspect.signature(m))
                except (TypeError, ValueError):
                    msig = ""
                rows.append({"module": f"{mod.__name__}.{name}", "name": mname, "kind": "method",
                             "signature": msig, "doc": (inspect.getdoc(m) or "")[:4000]})
    if depth < max_depth and hasattr(mod, "__path__"):
        for info in pkgutil.iter_modules(mod.__path__):
            try:
                sub = importlib.import_module(f"{mod.__name__}.{info.name}")
            except Exception as e:
                rows.append({"module": mod.__name__, "name": info.name, "kind": "module (import failed)",
                             "signature": "", "doc": repr(e)[:500]})
                continue
            walk(sub, rows, seen, depth + 1, max_depth, methods)


API = pd.DataFrame()
with step("bmll2 API") as s:
    import bmll2

    rows = []
    walk(bmll2, rows, set(), 0, 2, methods=True)
    API = pd.DataFrame(rows)
    save(API, "bmll2_api.csv")
    FOUND["bmll2_path"] = str(Path(bmll2.__file__).parent)
    FOUND["bmll2_top_level_functions"] = sorted(API[(API.module == "bmll2") & (API.kind == "function")].name)
    s.detail = f"{len(API)} entries; top-level functions: {FOUND['bmll2_top_level_functions'][:60]}"
''')

md("## 3. Data-access functions\n\nNo calls: just which functions look like loaders, and their parameters.")
code(r'''
LOADERS = pd.DataFrame()
FILTER_WORDS = ("ticker", "symbol", "listing", "object", "instrument", "isin", "figi", "filter", "where", "columns")
with step("data-access functions") as s:
    pat = re.compile(r"market_?data|get_data|load|query|read|table|level|l3|order_?book|trade|quote|file", re.I)
    cand = API[API.kind.isin(["function", "method"]) & API.name.str.contains(pat)].copy()
    cand["params"] = cand.signature.str.findall(r"(?:\(|,\s*)\*{0,2}(\w+)").apply(
        lambda ps: [p for p in ps if p not in ("self", "cls")])
    cand["has_ticker_filter"] = cand.params.apply(lambda ps: any(any(w in p.lower() for w in FILTER_WORDS) for p in ps))
    cand["mentions_l3"] = cand.doc.str.contains(r"\bl3\b|level ?3|market.by.order|order.by.order", case=False, regex=True)
    LOADERS = cand[["module", "name", "kind", "signature", "has_ticker_filter", "mentions_l3", "doc"]]
    save(LOADERS, "data_access_functions.csv")
    with open(OUT / "data_access_docs.md", "w") as f:
        for r in LOADERS.itertuples():
            f.write(f"## {r.module}.{r.name}{r.signature}\n\n{r.doc}\n\n")
    # table / dataset names mentioned anywhere in bmll2's docstrings
    names = sorted(set(re.findall(r"['\"]((?:l[123]|trades?|quotes?|cbbo|reference|market_?state|"
                                  r"auction\w*|order\w*)[a-z0-9_]*)['\"]", " ".join(API.doc), flags=re.I)))
    FOUND["table_names_in_docs"] = names
    s.detail = f"{len(LOADERS)} candidates; table names in docs: {names[:40]}"
''')

md("## 4. Simulator (`bmll2.simulation`)")
code(r'''
SIM = pd.DataFrame()
with step("bmll2.simulation API") as s:
    sim = importlib.import_module("bmll2.simulation")
    rows = []
    walk(sim, rows, set(), 0, 4, methods=True)
    SIM = pd.DataFrame(rows)
    save(SIM, "bmll2_simulation_api.csv")
    keys = ("exchange", "actor", "agent", "order", "model", "fill", "simulat", "run", "strategy", "book")
    pick = SIM[(SIM.kind == "class") & SIM.name.str.lower().str.contains("|".join(keys))]
    with open(OUT / "bmll2_simulation_docs.md", "w") as f:
        for r in pick.itertuples():
            f.write(f"## {r.module}.{r.name}{r.signature}\n\n{r.doc}\n\n")
            for m in SIM[(SIM.module == f"{r.module}.{r.name}") & (SIM.kind == "method")].itertuples():
                first = m.doc.splitlines()[0] if m.doc else ""
                f.write(f"- `{m.name}{m.signature}`: {first}\n")
            f.write("\n")
    wanted = ("PriceTimeExchange", "HistoricalActor", "HistoricalAuctionActor", "AlmgrenChrissModel", "KylesLambdaModel")
    FOUND["simulation_classes"] = {n: n in set(SIM.name) for n in wanted}
    s.detail = {"classes": int((SIM.kind == "class").sum()), **FOUND["simulation_classes"]}
''')

md(r'''
## 5. One-ticker L3 probe (optional, safe)

Runs only if section 3 found a loader that takes a **ticker / listing filter**, so it can never pull a
whole venue-day. It tries the table names found in the docs, records shape, columns, types and the codes in
text columns. Rows are saved only if `SAVE_SAMPLES = True`.
''')
code(r'''
PROBE = {}


def build_kwargs(params, table):
    kw = {}
    for p in params:
        lp = p.lower()
        if lp in ("market", "mic", "venue", "exchange", "markets", "mics"):
            kw[p] = [PROBE_MIC] if lp.endswith("s") else PROBE_MIC
        elif lp in ("date", "trade_date", "day", "start_date", "end_date", "dt"):
            kw[p] = PROBE_DATE.isoformat()
        elif lp in ("table", "table_name", "data_type", "dataset", "kind", "table_type", "name"):
            kw[p] = table
        elif lp in ("ticker", "symbol"):
            kw[p] = PROBE_TICKER
        elif lp in ("tickers", "symbols"):
            kw[p] = [PROBE_TICKER]
    return kw


with step("one-ticker L3 probe") as s:
    if not TRY_PROBE:
        raise RuntimeError("skipped (TRY_PROBE = False)")
    ok_loaders = LOADERS[LOADERS.has_ticker_filter & LOADERS.kind.eq("function")]
    if ok_loaders.empty:
        raise RuntimeError("skipped: no loader with a ticker filter (see data_access_docs.md); notebook 02 will follow the docs")
    # table names are lower case in the Lab ("l3"; "L3" is refused)
    tables = sorted({t.lower() for t in FOUND.get("table_names_in_docs", []) if re.match(r"l3|level", t, re.I)} | {"l3"})
    attempts = []
    for r in ok_loaders.itertuples():
        fn = getattr(importlib.import_module(r.module), r.name)
        params = list(inspect.signature(fn).parameters)
        for t in tables[:3]:
            kw = build_kwargs(params, t)
            if not any(k.lower() in ("ticker", "symbol", "tickers", "symbols") for k in kw):
                continue
            t0 = time.time()
            try:
                df = fn(**kw)
                df = df.to_pandas() if hasattr(df, "to_pandas") else df
                cats = {c: sorted(map(str, df[c].dropna().unique()))[:50] for c in df.columns
                        if not pd.api.types.is_numeric_dtype(df[c]) and df[c].nunique(dropna=True) <= 50}
                PROBE = {"loader": f"{r.module}.{r.name}", "kwargs": {k: str(v) for k, v in kw.items()},
                         "rows": len(df), "seconds": round(time.time() - t0, 1),
                         "columns": {c: str(d) for c, d in df.dtypes.items()}, "codes": cats}
                if SAVE_SAMPLES:
                    save(df.head(200), "l3_probe_200_rows.csv")
                break
            except Exception as e:
                attempts.append({"loader": f"{r.module}.{r.name}", "kwargs": {k: str(v) for k, v in kw.items()},
                                 "error": f"{type(e).__name__}: {str(e)[:400]}"})
        if PROBE:
            break
    (OUT / "l3_probe.json").write_text(json.dumps({"result": PROBE, "failed_attempts": attempts}, indent=1, default=str))
    if not PROBE:
        raise RuntimeError(f"no attempt succeeded ({len(attempts)} tried; see l3_probe.json)")
    s.detail = {k: PROBE[k] for k in ("loader", "rows", "seconds")}
''')

md("## 6. Example notebooks and docs in the Lab")
code(r'''
KEYWORDS = ("bmll2", "get_market_data", "simulation", "PriceTimeExchange", "HistoricalActor", "level 3", "l3")
EXAMPLES = []
with step("example notebooks and docs") as s:
    roots = [Path(FOUND.get("bmll2_path", "."))]
    if SCAN_HOME:
        roots += [Path.home(), Path.cwd()]
    roots += [Path(p) for p in ("/opt", "/srv", "/usr/local/share", "/usr/share/doc") if Path(p).exists()]
    seen, t_end, n = set(), time.time() + 90, 0
    snippets = open(OUT / "example_snippets.md", "w")
    for root in roots:
        for p in root.rglob("*"):
            if time.time() > t_end or n > 20000:
                break
            n += 1
            if p.suffix.lower() not in (".ipynb", ".md", ".rst", ".txt") or OUT.name in p.parts:
                continue
            try:
                if p in seen or p.stat().st_size > 3_000_000:
                    continue
                seen.add(p)
                text = p.read_text(errors="ignore")
            except Exception:
                continue
            low = text.lower()
            hits = [k for k in KEYWORDS if k.lower() in low]
            if "bmll2" not in low or len(hits) < 2:
                continue
            EXAMPLES.append({"path": str(p), "bytes": p.stat().st_size, "keywords": ", ".join(hits)})
            snippets.write(f"\n\n# {p}\n")
            if p.suffix == ".ipynb":
                try:
                    nb = json.loads(text)
                    for c in nb.get("cells", []):
                        src = "".join(c.get("source", []))
                        if any(k.lower() in src.lower() for k in KEYWORDS):
                            fence = "python" if c.get("cell_type") == "code" else ""
                            snippets.write(f"\n```{fence}\n{src[:4000]}\n```\n")
                except Exception:
                    snippets.write(text[:6000])
            else:
                snippets.write(text[:12000])
    snippets.close()
    save(pd.DataFrame(EXAMPLES or [{"path": "", "bytes": 0, "keywords": ""}]), "example_index.csv")
    s.detail = f"{len(EXAMPLES)} files mention bmll2 ({n} paths scanned)"
''')

md("## 7. Summary and the zip to download")
code(r'''
summary = {
    "run_at": datetime.now(timezone.utc).isoformat(),
    "environment": ENV,
    "found": FOUND,
    "l3_probe": {k: PROBE.get(k) for k in ("loader", "kwargs", "rows", "seconds")} if PROBE else None,
    "loaders": LOADERS[["module", "name", "signature", "has_ticker_filter", "mentions_l3"]].to_dict("records")
    if len(LOADERS) else [],
    "examples": EXAMPLES[:50],
    "steps_ok": sum(c["ok"] for c in CHECKS),
    "steps_failed": sum(not c["ok"] for c in CHECKS),
}
(OUT / "summary.json").write_text(json.dumps(summary, indent=1, default=str))
pd.DataFrame(CHECKS).to_csv(OUT / "steps.csv", index=False)
print(pd.DataFrame(CHECKS)[["ok", "step"]].to_string(index=False))
zp = shutil.make_archive("simp_lab_discovery", "zip", OUT)
print(f"\nDownload {zp} (file browser: right-click -> Download) and send it over.")
''')

nb = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                                   "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}
for c in nb["cells"]:
    lines = c["source"].split("\n")
    c["source"] = [l + "\n" for l in lines[:-1]] + [lines[-1]]
json.dump(nb, open(sys.argv[1], "w"), indent=1)
print("cells:", len(cells))
