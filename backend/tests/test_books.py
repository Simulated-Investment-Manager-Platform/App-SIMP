"""PM books: configs, construction, the known-answer index book, shorts and borrow, file and 13F
books, several books on one desk, the paper portfolio, desk routing and the book reports."""

from __future__ import annotations

import json
from datetime import date

import numpy as np
import pytest

from simp.config.run_config import BookConfig, RunConfig, preset
from simp.runs.engine import Engine
from simp.runs.orchestrator import output_hash
from tests.conftest import WINDOW

W = {"window": WINDOW.model_dump(mode="json"), "initial_aum": 1e9}


def _cfg(name: str, **kw: object) -> RunConfig:
    return preset(name, **{**W, **kw})


# --------------------------------------------------------------------------- config
def test_configs_validate_and_old_hashes_hold() -> None:
    assert '"books"' not in RunConfig().canonical_json() and '"paper"' not in RunConfig().canonical_json()
    for name in (
        "active_momentum",
        "active_reversal_ls",
        "active_low_vol",
        "active_130_30",
        "multi_pm_platform",
        "multi_pm_sector_neutral",
    ):
        _cfg(name)
    with pytest.raises(ValueError, match="signal books only"):
        BookConfig(source="index", signal=None, sector_neutral=True)
    assert '"sector_neutral"' not in _cfg("multi_pm_platform").canonical_json()
    with pytest.raises(ValueError, match="one book"):
        RunConfig(strategy="active_book")
    with pytest.raises(ValueError, match="sum to 1"):
        RunConfig(
            strategy="multi_book",
            books=[BookConfig(book_id="A", aum_share=0.5), BookConfig(book_id="B", aum_share=0.4)],
        )
    with pytest.raises(ValueError, match="borrow cash"):
        BookConfig(construction="long_short", gross_long=1.5, gross_short=0.2)
    with pytest.raises(ValueError, match="gross_short > 0"):
        BookConfig(construction="long_short")
    assert BookConfig(signal="reversal").defaults()[3:] == ("ARRIVAL", "HIGH", 3.0)


def test_sic_sectors() -> None:
    from simp.data.sectors import sic_to_sector
    from simp.data.synthetic.generator import SECTOR_SIC

    assert all(sic_to_sector(v) == k for k, v in SECTOR_SIC.items())
    assert sic_to_sector(3674) == "TECH" and sic_to_sector(2834) == "HLTH" and sic_to_sector(None) == "UNKN"


# --------------------------------------------------------------------------- construction
def test_construction_shapes_and_no_look_ahead(md) -> None:  # type: ignore[no-untyped-def]
    import dataclasses

    from simp.strategies.books.construct import benchmark_weights, build, risk_model

    i = md.D - 40
    u = md.member[i] & np.isfinite(md.prc[i])
    tilt = build(md, i, BookConfig(signal="momentum", te_target_bps=200), u)
    assert tilt.weights.min() >= 0 and tilt.weights.sum() == pytest.approx(1.0, abs=1e-9)
    assert tilt.weights.max() <= 0.05 + 1e-9
    b = benchmark_weights(md, i)
    te = risk_model(md, i, np.flatnonzero(u | (b > 0))).te_bps(tilt.weights - b)  # type: ignore[union-attr]
    assert te == pytest.approx(200, rel=0.05)
    top = build(md, i, BookConfig(signal="low_vol", construction="top", weighting="equal"), u)
    held = top.weights[top.weights > 0]
    assert (
        len(held) == int(top.info["long"]) and np.allclose(held, held[0]) and held.sum() == pytest.approx(1.0)
    )
    ls = build(
        md, i, BookConfig(signal="reversal", construction="long_short", gross_long=1.3, gross_short=0.3), u
    )
    assert ls.weights[ls.weights > 0].sum() == pytest.approx(1.3) and ls.weights[
        ls.weights < 0
    ].sum() == pytest.approx(-0.3)
    # data after the decision session cannot move the weights
    future = md.ret.copy()
    future[i + 1 :] = 0.5
    md2 = dataclasses.replace(md, ret=future)
    again = build(md2, i, BookConfig(signal="momentum", te_target_bps=200), u)
    assert np.array_equal(again.weights, tilt.weights)


def test_new_signals(md) -> None:  # type: ignore[no-untyped-def]
    import dataclasses

    from simp.strategies.books.construct import benchmark_weights, signal

    i = md.D - 40
    h, _ = signal(md, i, "high_52w", 252, 0)
    ok = np.isfinite(h)
    assert ok.sum() > 100 and (h[ok] > 0).all() and (h[ok] <= 1.0 + 1e-12).all() and (h[ok] == 1.0).any()
    lb, _ = signal(md, i, "low_beta", 252, 0)
    r = np.nan_to_num(md.ret[max(0, i - 251) : i + 1], nan=0.0)
    m = r @ benchmark_weights(md, i)
    j = int(np.flatnonzero(np.isfinite(lb))[0])
    assert -lb[j] == pytest.approx(np.polyfit(m, r[:, j], 1)[0], rel=1e-9)
    future = md.ret.copy()
    future[i + 1 :] = 0.5
    md2 = dataclasses.replace(md, ret=future)
    for kind in ("high_52w", "low_beta"):
        assert np.array_equal(signal(md2, i, kind, 252, 0)[0], signal(md, i, kind, 252, 0)[0], equal_nan=True)


@pytest.mark.parametrize(
    "kw",
    [
        {"signal": "high_52w", "te_target_bps": 250},
        {"signal": "low_beta", "construction": "top"},
        {"signal": "momentum", "construction": "long_short", "gross_long": 1.3, "gross_short": 0.3},
        {"signal": "reversal", "construction": "long_short", "gross_long": 1.0, "gross_short": 1.0},
    ],
)
def test_sector_neutral_books_hold_index_sector_weights(md, kw) -> None:  # type: ignore[no-untyped-def]
    from simp.strategies.books.construct import benchmark_weights, build, sector_codes

    i = md.D - 40
    u = md.member[i] & np.isfinite(md.prc[i])
    book = BookConfig(sector_neutral=True, **kw)
    w = build(md, i, book, u).weights
    sec, names = sector_codes(md)
    assert len(names) > 5
    b = np.where(u, benchmark_weights(md, i), 0.0)
    b /= b.sum()
    net = book.gross_long - book.gross_short
    for g in np.unique(sec[u]):
        assert w[sec == g].sum() == pytest.approx(net * b[sec == g].sum(), abs=1e-9)
    if book.construction == "long_short":
        assert w[w > 0].sum() == pytest.approx(book.gross_long) and w[w < 0].sum() == pytest.approx(
            -book.gross_short
        )
    plain = build(md, i, BookConfig(**kw), u).weights  # without neutrality the sectors drift
    gap = max(abs(plain[sec == g].sum() - net * b[sec == g].sum()) for g in np.unique(sec[u]))
    assert gap > 1e-3


# --------------------------------------------------------------------------- engine runs
@pytest.fixture(scope="module")
def runs(md):  # type: ignore[no-untyped-def]
    out = {}
    for name in (
        "index_via_books",
        "active_momentum",
        "active_reversal_ls",
        "multi_pm_platform",
        "multi_pm_sector_neutral",
    ):
        cfg = _cfg(name)
        out[name] = (cfg, Engine(cfg, md, "01BK" + name.upper()[:12]).run())
    return out


def test_index_book_reproduces_the_index_fund(md, runs) -> None:  # type: ignore[no-untyped-def]
    base = Engine(RunConfig.model_validate(W), md, "01BKBASE").run()
    _, out = runs["index_via_books"]
    assert output_hash(out) == output_hash(base)
    assert [r.nav for r in out.nav] == [r.nav for r in base.nav]
    assert {o.book_id for o in out.pm_orders} == {"INDEX"}


def test_signal_book_orders_carry_the_pm_view(runs) -> None:  # type: ignore[no-untyped-def]
    _, out = runs["active_momentum"]
    reb = [o for o in out.pm_orders if o.reason in ("REBALANCE", "ENTRY", "EXIT")]
    assert reb and {o.instruction for o in reb} == {"VWAP_DAY"} and {o.urgency for o in reb} == {"MEDIUM"}
    assert {o.alpha_half_life_days for o in reb} == {60.0} and {o.book_id for o in out.pm_orders} == {"MOM"}
    rows = out.books["MOM"]
    assert rows[-1]["nav"] == pytest.approx(out.nav[-1].nav) and rows[-1]["short_value"] == 0


def test_long_short_book_shorts_and_pays_borrow(runs) -> None:  # type: ignore[no-untyped-def]
    _, out = runs["active_reversal_ls"]
    rows = out.books["REV"]
    assert max(r["short_value"] for r in rows) > 0.5 * rows[0]["nav"]
    assert sum(r["borrow"] for r in rows) > 0
    gross = [(r["long_value"] + r["short_value"]) / r["nav"] for r in rows[5:]]
    assert 1.5 < float(np.median(gross)) < 2.1
    assert any(o.side == "SELL" and o.reason == "ENTRY" for o in out.pm_orders)  # opening shorts


def test_multi_book_shares_one_desk(runs) -> None:  # type: ignore[no-untyped-def]
    cfg, out = runs["multi_pm_platform"]
    assert set(out.books) == {b.book_id for b in cfg.books}
    last = {b: rows[-1]["nav"] for b, rows in out.books.items()}
    assert sum(last.values()) == pytest.approx(out.nav[-1].nav, abs=0.05)
    book_of = {o.pm_order_id: o.book_id for o in out.pm_orders}
    crossed = {book_of[f.pm_order_id] for f in out.fills if f.fill_model == "NETTING_CROSS"}
    assert len(crossed) >= 2, "opposite orders from different books cross internally"


@pytest.mark.parametrize("name", ["multi_pm_platform", "multi_pm_sector_neutral"])
def test_book_pnl_splits_into_realised_unrealised_and_costs(runs, name) -> None:  # type: ignore[no-untyped-def]
    cfg, out = runs[name]
    for b in cfg.books:
        prev_nav, prev_u = b.aum_share * cfg.initial_aum, 0.0
        for x in out.books[b.book_id]:
            net = x["nav"] - prev_nav - x["flow"]
            parts = x["realised"] + x["unrealised"] - prev_u + x["income"]
            parts -= x["trading_cost"] + x["fees"] + x["borrow"]
            assert parts == pytest.approx(net, abs=0.01), (b.book_id, x["date"])
            prev_nav, prev_u = x["nav"], x["unrealised"]
    assert any(x["realised"] != 0 for x in out.books[cfg.books[1].book_id])


def test_sector_neutral_pods_share_one_desk(md, runs) -> None:  # type: ignore[no-untyped-def]
    from simp.analytics.books import book_reports
    from simp.analytics.tca import build_tca

    cfg, out = runs["multi_pm_sector_neutral"]
    assert set(out.books) == {"CORE", "REV_SN", "H52_SN", "MOM_SN", "BAB_SN"}
    last = {b: rows[-1]["nav"] for b, rows in out.books.items()}
    assert sum(last.values()) == pytest.approx(out.nav[-1].nav, abs=0.05)
    book_of = {o.pm_order_id: o.book_id for o in out.pm_orders}
    crossed = {book_of[f.pm_order_id] for f in out.fills if f.fill_model == "NETTING_CROSS"}
    assert {"REV_SN", "MOM_SN"} <= crossed, "the two 130/30 pods trade against each other"
    assert max(r["short_value"] for r in out.books["REV_SN"]) > 0.2 * out.books["REV_SN"][0]["nav"]
    rules = {t.params.get("rule") for t in out.trader_orders}
    assert rules & {"fast-alpha-small", "fast-alpha-large"} and "medium-vwap" in rules
    tca, _ = build_tca(out, md, cfg.cost, str(cfg.timing.rule))
    rep = {b["book_id"]: b for b in book_reports(cfg, md, out, None, tca)["books"]}
    for bid in ("H52_SN", "BAB_SN"):  # long-only pods: sector weights stay near the index's
        sec = [x for x in rep[bid]["attribution"]["by_sector"] if x["sector"] != "CASH"]
        assert max(abs(x["avg_active_weight"]) for x in sec) < 0.01


def test_paper_portfolio_fills_at_decision_prices(md, runs) -> None:  # type: ignore[no-untyped-def]
    cfg, out = runs["active_momentum"]
    paper = Engine(cfg.model_copy(update={"execution_model": "T0"}), md, "01BKPAPER", paper=True).run()
    pm = {o.pm_order_id: o for o in paper.pm_orders}
    for f in paper.fills[:300]:
        o = pm[f.pm_order_id]
        assert f.price == pytest.approx(o.decision_price / o.quantity_adjustment_factor)
        assert f.fees_usd == f.commission_usd == 0.0
    assert paper.books["MOM"][-1]["nav"] > out.books["MOM"][-1]["nav"]  # no costs, no misses


def test_book_reports_add_up(md, runs) -> None:  # type: ignore[no-untyped-def]
    from simp.analytics.books import book_daily_rows, book_reports
    from simp.analytics.tca import build_tca

    cfg, out = runs["multi_pm_platform"]
    paper = Engine(cfg.model_copy(update={"execution_model": "T0"}), md, "01BKPAPERM", paper=True).run()
    tca, _ = build_tca(out, md, cfg.cost, str(cfg.timing.rule))
    rep = book_reports(cfg, md, out, paper, tca)
    assert {b["book_id"] for b in rep["books"]} == {"INDEX", "MOM", "REV", "LOWVOL"}
    for b in rep["books"]:
        at = b["attribution"]
        assert at["available"] and at["sectors_known"]
        assert at["allocation_bps"] + at["selection_bps"] == pytest.approx(
            at["holdings_active_bps"], abs=1e-6
        )
        im = b["implementation"]
        parts = sum(
            im[k] for k in ("delay_bps_pa", "execution_bps_pa", "explicit_bps_pa", "missed_trades_bps_pa")
        )
        assert im["other_bps_pa"] == pytest.approx(im["gap_bps_pa"] - parts)
        assert b["performance"]["te_bps"] > 0
    rev = next(b for b in rep["books"] if b["book_id"] == "REV")
    idx = next(b for b in rep["books"] if b["book_id"] == "INDEX")
    assert (
        rev["implementation"]["gap_bps_pa"] > idx["implementation"]["gap_bps_pa"]
    )  # weekly long-short costs more
    rows = book_daily_rows("01X", out, paper)
    assert rows and all(r["paper_nav"] is not None for r in rows)


def test_desk_routes_on_urgency_and_half_life(md) -> None:  # type: ignore[no-untyped-def]
    cfg = _cfg("active_reversal_ls", desk_policy="pm_books")
    out = Engine(cfg, md, "01BKROUTE").run()
    rules = {t.params.get("rule") for t in out.trader_orders}
    assert rules & {"fast-alpha-small", "fast-alpha-large"}
    fast = [t for t in out.trader_orders if t.params.get("rule") in ("fast-alpha-small", "fast-alpha-large")]
    assert {t.strategy for t in fast} <= {"ALGO_IS", "ALGO_POV"}


# --------------------------------------------------------------------------- file and 13F books
def _members(md, i: int, n: int) -> list[int]:  # type: ignore[no-untyped-def]
    return [int(j) for j in np.flatnonzero(md.member[i] & md.mapped & np.isfinite(md.prc[i]))[:n]]


def test_file_book_holds_the_file(md, tmp_path) -> None:  # type: ignore[no-untyped-def]
    i0 = md.cal.index(md.cal.on_or_after(WINDOW.bootstrap))
    js = _members(md, i0, 12)
    rows = ["available_from,ticker,weight"]
    rows += [f"{md.sessions[i0]},{md.tickers[j]},{1 / 10:.6f}" for j in js[:10]]
    rows += [f"{md.sessions[i0 + 30]},{md.tickers[j]},0.25" for j in js[8:12]]
    rows += [f"{md.sessions[i0 + 30]},NOT_A_TICKER,0.1"]
    f = tmp_path / "model.csv"
    f.write_text("\n".join(rows))
    cfg = RunConfig.model_validate(
        {
            **W,
            "strategy": "active_book",
            "fund_id": "ACTIVE_BOOK",
            "books": [{"book_id": "FILE", "source": "file", "file": str(f)}],
        }
    )
    out = Engine(cfg, md, "01BKFILE").run()
    held_early = {p for _, idx, _ in out.book_positions["FILE"][3:4] for p in idx}
    assert held_early == set(js[:10])
    held_late = set(out.book_positions["FILE"][-1][1])
    assert held_late == set(js[8:12])
    assert out.book_meta["FILE"]["flags"].get("FILE_WEIGHT_OUTSIDE_UNIVERSE")
    bad = cfg.model_copy(update={"books": [cfg.books[0].model_copy(update={"file_sha256": "0" * 64})]})
    with pytest.raises(Exception, match="sha256"):
        Engine(bad, md, "01BKFILEBAD")


INFO_TABLE = """<?xml version="1.0" encoding="UTF-8"?>
<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
{rows}
</informationTable>"""
ROW = """<infoTable><nameOfIssuer>{name}</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>{cusip}</cusip>
<value>{value}</value><shrsOrPrnAmt><sshPrnamt>{shares}</sshPrnamt><sshPrnamtType>{typ}</sshPrnamtType></shrsOrPrnAmt>
{put}<investmentDiscretion>SOLE</investmentDiscretion><votingAuthority><Sole>1</Sole><Shared>0</Shared><None>0</None></votingAuthority></infoTable>"""


def test_13f_import_maps_holdings_to_a_book(md, snapshot, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from simp.data.lake.store import Lake
    from simp.data.thirteenf import CusipMap, import_13f, parse_info_table, write_book_file

    sec = Lake().read(snapshot, "crsp", "stksecurityinfohist")
    c9 = {int(p): c for p, c in sec.select("permno", "cusip9").iter_rows()}
    i0 = md.cal.index(md.cal.on_or_after(WINDOW.bootstrap))
    js = _members(md, i0, 4)
    cus = [c9[int(md.permnos[j])] for j in js]

    def xml(rows: list[tuple[str, int, str, str]]) -> bytes:
        return INFO_TABLE.format(
            rows="\n".join(
                ROW.format(
                    name="X",
                    cusip=c,
                    value=v,
                    shares=v // 10,
                    typ=t,
                    put=f"<putCall>{p}</putCall>" if p else "",
                )
                for c, v, t, p in rows
            )
        ).encode()

    first = xml(
        [
            (cus[0], 600, "SH", ""),
            (cus[1], 400, "SH", ""),
            (cus[2], 999, "SH", "Call"),
            ("000000000", 50, "SH", ""),
        ]
    )
    holdings, skipped = parse_info_table(first)
    assert {h.cusip for h in holdings} == {cus[0], cus[1], "000000000"} and skipped["options"] == 1
    with pytest.raises(Exception, match="DTD"):
        parse_info_table(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><informationTable/>')
    d = tmp_path / "f13"
    d.mkdir()
    (d / "A-1.xml").write_bytes(first)
    (d / "A-2.xml").write_bytes(
        xml([(cus[2], 500, "SH", ""), (cus[3], 500, "SH", ""), (cus[0], 10, "PRN", "")])
    )
    (d / "A-3.xml").write_bytes(first)
    filed = [md.sessions[i0], md.sessions[i0 + 40]]
    (d / "filings.json").write_text(
        json.dumps(
            [
                {
                    "accession": "A-1",
                    "filing_date": str(filed[0]),
                    "report_date": str(date(2025, 6, 30)),
                    "form": "13F-HR",
                },
                {
                    "accession": "A-2",
                    "filing_date": str(filed[1]),
                    "report_date": str(date(2025, 9, 30)),
                    "form": "13F-HR",
                },
                {
                    "accession": "A-3",
                    "filing_date": str(filed[1]),
                    "report_date": str(date(2025, 9, 30)),
                    "form": "13F-HR/A",
                },
            ]
        )
    )
    res = import_13f(0, CusipMap.from_lake(snapshot), from_dir=d)
    assert res.skipped["amendments"] == 1 and res.skipped["principal"] == 1
    first_rows = [r for r in res.rows if r["available_from"] == str(filed[0])]
    assert {r["permno"] for r in first_rows} == {int(md.permnos[js[0]]), int(md.permnos[js[1]])}
    assert sum(r["weight"] for r in first_rows) == pytest.approx(1.0)
    assert res.filings[0]["mapped_value_share"] == pytest.approx(1000 / 1050)
    out_csv = tmp_path / "mgr_13f.csv"
    write_book_file(res, out_csv)
    cfg = RunConfig.model_validate(
        {
            **W,
            "strategy": "active_book",
            "fund_id": "ACTIVE_BOOK",
            "books": [{"book_id": "F13", "source": "file", "file": str(out_csv)}],
        }
    )
    out = Engine(cfg, md, "01BK13F").run()
    assert set(out.book_positions["F13"][-1][1]) == {js[2], js[3]}
