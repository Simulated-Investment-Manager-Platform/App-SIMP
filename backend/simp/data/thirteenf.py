"""13F holdings from SEC EDGAR -> a model-portfolio file for a ``file`` book.

A 13F-HR lists a manager's long US equity positions at each quarter end and is filed up to 45
days later. The import:

1. lists the manager's 13F-HR filings (data.sec.gov submissions JSON); amendments (13F-HR/A)
   and notices (13F-NT) are skipped and counted;
2. reads each filing's information table (XML), drops options (putCall) and principal amounts
   (bonds), and sums value and shares by CUSIP;
3. maps CUSIP to CRSP permno with stksecurityinfohist (9-character CUSIP valid at the report
   date, then the 8-character issue CUSIP, then any date);
4. writes one row per holding: available_from = the filing date (the book trades at the close of
   the first session on or after it, so nothing is known before it was public), permno, weight
   (share of the mapped value), plus ticker, CUSIP, report period and value for reference.

The book then keeps the S&P 500 members and rescales them to the file's gross weight
(``renormalize``), so a 13F book is "the S&P 500 part of this manager's book". What 13F cannot
tell you: when inside the quarter the manager traded, shorts, non-US holdings, or cash.

SEC asks automated clients to identify themselves: set SIMP_SEC_USER_AGENT to "Name contact"
(https://www.sec.gov/os/accessing-edgar-data). Requests are spaced to stay under 10 per second.
Values before 2023-01-03 are in thousands of dollars and are converted.
"""

from __future__ import annotations

import json
import os
import time
import xml.etree.ElementTree as ET  # noqa: S405 - DTDs and entities are rejected before parsing
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from simp.errors import ConfigError, SourceUnavailableError

SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SUBMISSIONS_PAGE = "https://data.sec.gov/submissions/{name}"
ARCHIVE = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/"
DOLLAR_VALUES_FROM = date(2023, 1, 3)


@dataclass
class Filing:
    accession: str
    filing_date: date
    report_date: date
    form: str


@dataclass
class Holding:
    cusip: str
    issuer: str
    value_usd: float
    shares: float


@dataclass
class ImportResult:
    rows: list[dict[str, Any]]
    filings: list[dict[str, Any]] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------- HTTP
class Edgar:
    def __init__(self, user_agent: str | None = None, pause_s: float = 0.15) -> None:
        ua = user_agent or os.environ.get("SIMP_SEC_USER_AGENT")
        if not ua:
            raise ConfigError(
                "SEC EDGAR needs a User-Agent naming you and a contact: set SIMP_SEC_USER_AGENT, e.g. "
                '"Your Name your-contact" (https://www.sec.gov/os/accessing-edgar-data)'
            )
        self.ua, self.pause_s, self._last = ua, pause_s, 0.0

    def get(self, url: str) -> bytes:
        import httpx

        wait = self.pause_s - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        r = httpx.get(url, headers={"User-Agent": self.ua, "Accept-Encoding": "gzip"}, timeout=30.0)
        if r.status_code != 200:
            raise SourceUnavailableError(f"SEC EDGAR {url}: HTTP {r.status_code}")
        return r.content

    def filings(self, cik: int) -> list[Filing]:
        data = json.loads(self.get(SUBMISSIONS.format(cik=cik)))
        blocks = [data.get("filings", {}).get("recent", {})]
        for f in data.get("filings", {}).get("files", []):
            blocks.append(json.loads(self.get(SUBMISSIONS_PAGE.format(name=f["name"]))))
        out = []
        for b in blocks:
            for acc, fd, rd, form in zip(
                b.get("accessionNumber", []),
                b.get("filingDate", []),
                b.get("reportDate", []),
                b.get("form", []),
                strict=False,
            ):
                if form.startswith("13F") and fd and rd:
                    out.append(Filing(acc, date.fromisoformat(fd), date.fromisoformat(rd), form))
        return sorted(out, key=lambda f: (f.filing_date, f.accession))

    def info_table(self, cik: int, accession: str) -> bytes:
        base = ARCHIVE.format(cik=cik, acc=accession.replace("-", ""))
        index = json.loads(self.get(base + "index.json"))
        names = [
            it["name"] for it in index.get("directory", {}).get("item", []) if it["name"].endswith(".xml")
        ]
        for n in sorted(names, key=lambda n: n == "primary_doc.xml"):  # the info table is the other XML
            body = self.get(base + n)
            if b"informationTable" in body or b"infoTable" in body:
                return body
        raise SourceUnavailableError(f"13F {accession}: no information table among {names}")


# ---------------------------------------------------------------------------- parsing
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_info_table(xml: bytes) -> tuple[list[Holding], dict[str, int]]:
    """Equity holdings by CUSIP (options and principal amounts dropped)."""
    head = xml[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in xml.upper():
        raise SourceUnavailableError("13F information table carries a DTD or entities; refusing to parse it")
    root = ET.fromstring(xml)  # noqa: S314 - DTDs and entities rejected above
    skipped = {"options": 0, "principal": 0}
    agg: dict[str, Holding] = {}
    for el in root.iter():
        if _local(el.tag) != "infoTable":
            continue
        vals: dict[str, str] = {}
        for c in el.iter():
            t = _local(c.tag)
            if c.text and c.text.strip() and t not in vals:
                vals[t] = c.text.strip()
        if vals.get("putCall"):
            skipped["options"] += 1
            continue
        if vals.get("sshPrnamtType", "SH").upper() != "SH":
            skipped["principal"] += 1
            continue
        cusip = vals.get("cusip", "").upper()
        if len(cusip) < 8:
            continue
        h = agg.setdefault(cusip, Holding(cusip, vals.get("nameOfIssuer", ""), 0.0, 0.0))
        h.value_usd += float(vals.get("value", "0").replace(",", "") or 0)
        h.shares += float(vals.get("sshPrnamt", "0").replace(",", "") or 0)
    return list(agg.values()), skipped


# ---------------------------------------------------------------------------- CUSIP -> permno
class CusipMap:
    """CUSIP -> permno from CRSP stksecurityinfohist rows (permno, start, end, cusip, cusip9, ticker)."""

    def __init__(self, rows: list[tuple[int, date, date, str | None, str | None, str | None]]) -> None:
        self.by9: dict[str, list[tuple[date, date, int, str]]] = {}
        self.by8: dict[str, list[tuple[date, date, int, str]]] = {}
        for p, d0, d1, c8, c9, tk in rows:
            if c9:
                self.by9.setdefault(c9.upper(), []).append((d0, d1, int(p), tk or ""))
            if c8:
                self.by8.setdefault(c8.upper()[:8], []).append((d0, d1, int(p), tk or ""))

    def lookup(self, cusip: str, on: date) -> tuple[int, str] | None:
        for table, key in ((self.by9, cusip[:9]), (self.by8, cusip[:8])):
            cands = table.get(key, [])
            for d0, d1, p, tk in cands:
                if d0 <= on <= d1:
                    return p, tk
            if cands:
                d0, d1, p, tk = max(cands)
                return p, tk
        return None

    @classmethod
    def from_lake(cls, snapshot: str | None = None, root: str | None = None) -> CusipMap:
        from simp.data.lake.store import Lake
        from simp.runs.orchestrator import latest_snapshot

        lake = Lake(Path(root)) if root else Lake()
        df = lake.read(snapshot or latest_snapshot(), "crsp", "stksecurityinfohist")
        rows = df.select("permno", "secinfostartdt", "secinfoenddt", "cusip", "cusip9", "ticker").iter_rows()
        return cls(list(rows))


# ---------------------------------------------------------------------------- import
def build_rows(
    filings: list[tuple[Filing, list[Holding]]], cmap: CusipMap
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    report: list[dict[str, Any]] = []
    for f, holdings in filings:
        unit = 1.0 if f.filing_date >= DOLLAR_VALUES_FROM else 1000.0
        mapped: dict[int, dict[str, Any]] = {}
        total = 0.0
        for h in holdings:
            v = h.value_usd * unit
            total += v
            hit = cmap.lookup(h.cusip, f.report_date)
            if hit is None:
                continue
            p, tk = hit
            m = mapped.setdefault(
                p, {"permno": p, "ticker": tk, "cusip": h.cusip, "value_usd": 0.0, "shares": 0.0}
            )
            m["value_usd"] += v
            m["shares"] += h.shares
        mv = sum(m["value_usd"] for m in mapped.values())
        for m in sorted(mapped.values(), key=lambda m: -m["value_usd"]):
            rows.append(
                {
                    "available_from": f.filing_date.isoformat(),
                    "report_period": f.report_date.isoformat(),
                    "permno": m["permno"],
                    "ticker": m["ticker"],
                    "cusip": m["cusip"],
                    "weight": m["value_usd"] / mv if mv else 0.0,
                    "value_usd": m["value_usd"],
                    "shares": m["shares"],
                }
            )
        report.append(
            {
                "accession": f.accession,
                "filing_date": f.filing_date.isoformat(),
                "report_period": f.report_date.isoformat(),
                "holdings": len(holdings),
                "mapped": len(mapped),
                "value_usd": total,
                "mapped_value_share": mv / total if total else 0.0,
            }
        )
    return rows, report


def import_13f(
    cik: int,
    cmap: CusipMap,
    *,
    start: date | None = None,
    end: date | None = None,
    edgar: Edgar | None = None,
    from_dir: Path | None = None,
) -> ImportResult:
    """Fetch (or, with ``from_dir``, read ``filings.json`` + ``<accession>.xml`` saved earlier)."""
    skipped: dict[str, int] = {"amendments": 0, "notices": 0, "options": 0, "principal": 0}
    if from_dir is not None:
        meta = json.loads((from_dir / "filings.json").read_text())
        filings = [
            Filing(
                m["accession"],
                date.fromisoformat(m["filing_date"]),
                date.fromisoformat(m["report_date"]),
                m["form"],
            )
            for m in meta
        ]
    else:
        edgar = edgar or Edgar()
        filings = edgar.filings(cik)
    got: list[tuple[Filing, list[Holding]]] = []
    for f in filings:
        if f.form == "13F-HR/A":
            skipped["amendments"] += 1
            continue
        if f.form != "13F-HR":
            skipped["notices"] += 1
            continue
        if (start and f.filing_date < start) or (end and f.filing_date > end):
            continue
        if from_dir is not None:
            xml = (from_dir / f"{f.accession}.xml").read_bytes()
        else:
            assert edgar is not None  # noqa: S101 - set above when reading from EDGAR
            xml = edgar.info_table(cik, f.accession)
        holdings, sk = parse_info_table(xml)
        for k, v in sk.items():
            skipped[k] += v
        got.append((f, holdings))
    rows, report = build_rows(got, cmap)
    return ImportResult(rows, report, skipped)


def write_book_file(res: ImportResult, out: Path) -> None:
    import polars as pl

    out.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(res.rows, infer_schema_length=None).write_csv(out)
    out.with_suffix(".coverage.json").write_text(
        json.dumps({"filings": res.filings, "skipped": res.skipped}, indent=1)
    )
