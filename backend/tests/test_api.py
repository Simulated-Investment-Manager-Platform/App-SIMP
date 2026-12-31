"""API tests against the test database: run lifecycle, lineage, TCA, exports rights, roles,
and the OpenAPI contract (diffed against the committed schema)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import WINDOW

OPENAPI = Path(__file__).parent / "golden" / "openapi.json"


@pytest.fixture(scope="module")
def client(db):  # type: ignore[no-untyped-def]
    from simp.api.app import app

    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def run_id(client):  # type: ignore[no-untyped-def]
    from simp.runs.orchestrator import execute

    cfg = {"window": WINDOW.model_dump(mode="json"), "initial_aum": 1e9, "name": "api test"}
    r = client.post("/api/runs", json=cfg, headers={"x-simp-user": "tanish"})
    assert r.status_code == 200, r.text
    rid = r.json()["run_id"]
    # inline queue starts a thread; execute synchronously as well is unsafe, so wait for DONE
    import time

    for _ in range(600):
        s = client.get(f"/api/runs/{rid}").json()
        if s["status"] in ("DONE", "FAILED"):
            break
        time.sleep(0.5)
    assert s["status"] == "DONE", s.get("error")
    assert execute  # imported for side-effect-free reference
    return rid


def test_openapi_contract(client) -> None:  # type: ignore[no-untyped-def]
    live = client.get("/openapi.json").json()
    if not OPENAPI.exists():
        pytest.skip("no committed schema yet; run scripts/update_openapi.py")
    committed = json.loads(OPENAPI.read_text())
    assert sorted(live["paths"]) == sorted(committed["paths"]), (
        "API paths changed: regenerate the TypeScript client"
    )
    assert live["components"]["schemas"].keys() == committed["components"]["schemas"].keys()


def test_viewer_cannot_submit(client) -> None:  # type: ignore[no-untyped-def]
    r = client.post("/api/runs", json={}, headers={"x-simp-user": "andrew"})
    assert r.status_code == 403


def test_run_audit_and_summary(client, run_id) -> None:  # type: ignore[no-untyped-def]
    r = client.get(f"/api/runs/{run_id}").json()
    s = r["summary"]
    assert s["audit"]["passed"] and s["audit"]["lineage_complete"]
    assert s["data_label"] == "SYNTHETIC"
    assert s["mapping"]["traded_notional_mapped_share"] >= 0.995
    assert r["output_hash"] and r["data_snapshot_hashes"]["lake_snapshot"]


def test_books_endpoint_reports_the_fund_as_one_book(client, run_id) -> None:  # type: ignore[no-untyped-def]
    b = client.get(f"/api/runs/{run_id}/books").json()
    assert [x["book_id"] for x in b["books"]] == ["FUND"] and list(b["daily"]) == ["FUND"]
    fund = b["books"][0]
    assert fund["implementation"]["available"] and fund["attribution"]["available"]
    day = b["daily"]["FUND"][-1]
    assert day["nav"] > 0 and day["paper_nav"] > 0


def test_multi_book_run_persists_books(client) -> None:  # type: ignore[no-untyped-def]
    import time

    from simp.config.run_config import preset

    cfg = preset("multi_pm_platform", window=WINDOW, initial_aum=1e9).model_dump(mode="json")
    r = client.post("/api/runs", json=cfg, headers={"x-simp-user": "tanish"})
    assert r.status_code == 200, r.text
    rid = r.json()["run_id"]
    for _ in range(1200):
        s = client.get(f"/api/runs/{rid}").json()
        if s["status"] in ("DONE", "FAILED"):
            break
        time.sleep(0.5)
    assert s["status"] == "DONE", s.get("error")
    b = client.get(f"/api/runs/{rid}/books").json()
    assert {x["book_id"] for x in b["books"]} == {"INDEX", "MOM", "REV", "LOWVOL"} == set(b["daily"])
    pm = client.get(f"/api/runs/{rid}/orders", params={"level": "pm", "limit": 1000}).json()
    assert pm["total"] > 0
    # the PM book page: daily P&L split, implementation costs and each day's buys and sells
    mom = client.get(f"/api/runs/{rid}/orders", params={"level": "pm", "book": "MOM", "limit": 1}).json()
    assert 0 < mom["total"] < pm["total"]
    d = client.get(f"/api/runs/{rid}/books/MOM", params={"top": 5}).json()
    assert d["report"]["book_id"] == "MOM" and d["daily"]
    assert sum(x["n_orders"] for x in d["daily"]) == mom["total"]
    assert any(x["realised_pnl_usd"] for x in d["daily"]) and d["daily"][-1]["unrealised_pnl_usd"] is not None
    assert sum(x["execution_usd"] + x["delay_usd"] for x in d["daily"]) != 0
    day, top = next(iter(d["orders"].items()))
    assert top[0]["ticker"] and len([o for o in top if o["side"] == "BUY"]) <= 5
    assert client.get(f"/api/runs/{rid}/books/NOPE").status_code == 404


def test_lineage_and_orders(client, run_id) -> None:  # type: ignore[no-untyped-def]
    page = client.get(f"/api/runs/{run_id}/orders", params={"level": "pm", "limit": 5}).json()
    assert page["total"] > 0
    pm = page["rows"][0]["pm_order_id"]
    lin = client.get(f"/api/orders/{pm}/lineage").json()
    assert lin["trader_orders"] and lin["fills"] and lin["timeline"][0]["kind"] == "decision"
    # each fill's cost and the order's execution summary (the fill callout and the order page)
    x = lin["execution"]
    assert x["executed"] == pytest.approx(sum(f["quantity"] for f in lin["fills"]))
    assert x["executed"] + x["unexecuted"] >= x["ordered"] - 1e-6 and x["legs"]
    c = lin["fills"][0]["cost"]
    assert c["fill_no"] == 1 and set(c["benchmarks"]) >= {"mid", "arrival", "decision", "close"}
    assert any(e.get("fill_id") == lin["fills"][0]["fill_id"] for e in lin["timeline"])
    for lvl in ("trader", "child", "fill"):
        assert client.get(f"/api/runs/{run_id}/orders", params={"level": lvl, "limit": 3}).status_code == 200


def test_tca_endpoints(client, run_id) -> None:  # type: ignore[no-untyped-def]
    t = client.get(f"/api/runs/{run_id}/tca", params={"group_by": "size_bucket"}).json()
    assert t["weighting"] == "notional" and t["groups"]
    for m in ("T0", "MOC", "VWAP", "ARRIVAL", "HANDOFF"):
        assert (
            client.get(f"/api/runs/{run_id}/tca", params={"method": m, "metric": "vs_close"}).status_code
            == 200
        )
    assert client.get(f"/api/runs/{run_id}/tca/heatmap").json()["cells"]
    assert client.get(f"/api/runs/{run_id}/tca/methods").json()["methods"]


def test_cost_models_against_realised(client, run_id) -> None:  # type: ignore[no-untyped-def]
    assert any(m["name"] == "simp_t1" for m in client.get("/api/tca/cost-models").json()["models"])
    r = client.get(f"/api/runs/{run_id}/tca/cost-models").json()
    assert r["available"], r
    assert r["orders"] > 0 and r["compared"] + r["not_continuous"] + r["no_inputs"] <= r["orders"]
    if r["compared"]:
        t1 = next(m for m in r["models"] if m["name"] == "simp_t1")
        assert t1["predicted_bps"] is not None and t1["mae_bps"] >= 0 and r["best"]
    # one order, for the lineage drawer
    pm = client.get(f"/api/runs/{run_id}/orders", params={"level": "pm", "limit": 50}).json()
    ids = [x["pm_order_id"] for x in pm["rows"]][:5]
    assert ids
    for pid in ids:
        o = client.get(f"/api/orders/{pid}/cost-models")
        assert o.status_code == 200 and "available" in o.json()
        if o.json()["available"]:
            assert any(m["name"] == "simp_t1" and m["predicted_bps"] is not None for m in o.json()["models"])
    assert client.get("/api/orders/nope/cost-models").status_code == 404


def test_exports_refuse_raw_and_watermark(client, run_id) -> None:  # type: ignore[no-untyped-def]
    r = client.post("/api/exports", json={"run_id": run_id, "table": "market_daily"})
    assert r.status_code == 403
    r = client.post("/api/exports", json={"run_id": run_id, "table": "tca_order"})
    assert r.status_code == 200
    assert r.text.startswith("# SIMP export") and "SYNTHETIC" in r.text.splitlines()[0]


def test_export_works_for_live_data(client, run_id) -> None:  # type: ignore[no-untyped-def]
    """The watermark also travels in a header, which can only carry plain characters."""
    from sqlalchemy import text

    from simp.db.session import get_engine

    def label(value: str) -> None:
        with get_engine().begin() as c:
            c.execute(text("update run set data_label=:v where run_id=:r"), {"v": value, "r": run_id})

    label("CRSP")
    try:
        r = client.post("/api/exports", json={"run_id": run_id, "table": "nav_daily"})
    finally:
        label("SYNTHETIC")
    assert r.status_code == 200 and "not for redistribution" in r.headers["x-simp-watermark"]


def test_merger_cannot_be_approved(client) -> None:  # type: ignore[no-untyped-def]
    ca = client.get("/api/data/corporate-actions", params={"type": "MG"}).json()
    if not ca:
        pytest.skip("no merger in the small world")
    x = ca[0]
    r = client.post(
        f"/api/data/corporate-actions/{x['permno']}/{x['ex_date']}/MG", json={"status": "APPROVED"}
    )
    assert r.status_code == 422


def test_export_t2_needs(run_id) -> None:  # type: ignore[no-untyped-def]
    """The (date, ticker) list for the puller's Trades Plus stage comes from a run's algo orders."""
    from simp.cli.main import t2_needs

    df = t2_needs(run_id)
    assert set(df.columns) == {"date", "permno", "listing_id", "sip_listing_id", "ticker"}
    assert df.height > 0 and df.drop_nulls("ticker").height > 0
    assert df.select("date", "permno").is_unique().all()


def test_fill_probability_endpoint(client, run_id) -> None:  # type: ignore[no-untyped-def]
    import time

    off = client.get(f"/api/runs/{run_id}/tca/fill").json()
    assert off["available"] is False and off["model"] == "always"
    cfg = {
        "window": WINDOW.model_dump(mode="json"),
        "initial_aum": 1e9,
        "name": "api fill test",
        "fill": {"model": "queue"},
    }
    h = {"x-simp-user": "tanish"}
    chk = client.post("/api/runs/check", json=cfg, headers=h).json()
    assert any(c["name"] == "fill model" and c["ok"] for c in chk["checks"])
    rid = client.post("/api/runs", json=cfg, headers=h).json()["run_id"]
    for _ in range(600):
        s = client.get(f"/api/runs/{rid}").json()
        if s["status"] in ("DONE", "FAILED"):
            break
        time.sleep(0.5)
    assert s["status"] == "DONE", s.get("error")
    f = client.get(f"/api/runs/{rid}/tca/fill").json()
    assert f["available"] and f["model"] == "queue" and f["calibration"]
    assert 0 <= f["total"]["fill_rate"] <= 1
    t = client.get(f"/api/runs/{rid}/tca", params={"group_by": "main_strategy"}).json()
    assert t["groups"]
    fm = client.get("/api/fill/models").json()
    assert "surfaces" in fm and "validation" in fm
