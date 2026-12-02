"""TCA regression data (docs/tca-regression.md): start-to-close features from the 30-minute data, no
lookahead, ADV30, the Lab plan, and joining the Lab's target."""

from __future__ import annotations

import io
import math
import zipfile
from datetime import date

import numpy as np
import polars as pl
import pytest

from simp.data import stc_features as sf
from simp.data.lake.store import Lake


@pytest.fixture(scope="module")
def feats(snapshot: str) -> pl.DataFrame:
    return sf.features(Lake(), snapshot)


def test_book_30m_carries_midpoints_and_relative_spread(snapshot: str) -> None:
    bk = Lake().read(snapshot, "derived", "book_30m")
    assert {"mid_open", "mid_high", "mid_low", "mid_close", "spread_bps"} <= set(bk.columns)
    ok = bk.drop_nulls(["mid_open", "mid_close", "mid_high", "mid_low"])
    assert (ok["mid_high"] >= ok[["mid_open", "mid_close"]].max_horizontal() - 1e-9).all()
    assert (ok["mid_low"] <= ok[["mid_open", "mid_close"]].min_horizontal() + 1e-9).all()


def test_start_to_close_features_shrink_with_a_later_start(feats: pl.DataFrame) -> None:
    g = (
        feats.drop_nulls("hist_stc_vol_bps")
        .group_by("bucket")
        .agg(pl.col("hist_stc_vol_bps").median(), pl.col("hist_stc_volume_frac").median())
        .sort("bucket")
    )
    assert g.height == sf.N_BUCKETS
    assert (g["hist_stc_vol_bps"].diff().drop_nulls() < 0).all()
    assert (g["hist_stc_volume_frac"].diff().drop_nulls() < 0).all()
    assert g["hist_stc_volume_frac"][0] == pytest.approx(1.0)


def test_history_uses_only_previous_sessions(snapshot: str, feats: pl.DataFrame) -> None:
    paths = sf.bucket_paths(Lake().read(snapshot, "derived", "book_30m"))
    assert paths is not None
    p = int(feats.drop_nulls("hist_stc_vol_bps")["permno"][0])
    one = paths.filter((pl.col("permno") == p) & (pl.col("bucket") == 4)).sort("date")
    k = 40  # the 41st session with 30-minute data: its history is sessions 11..40
    d = one["date"][k]
    rv = one["rv_after"].to_numpy()[k - sf.WINDOW : k]
    sp = one["spread_after"].to_numpy()[k - sf.WINDOW : k]
    row = feats.filter((pl.col("permno") == p) & (pl.col("bucket") == 4) & (pl.col("date") == d)).row(
        0, named=True
    )
    assert row["hist_stc_vol_bps"] == pytest.approx(math.sqrt(rv.mean()) * 1e4, rel=1e-9)
    assert row["hist_stc_spread_bps"] == pytest.approx(sp.mean(), rel=1e-9)
    assert row["hist_days"] == sf.WINDOW


def test_adv30_is_consolidated_volume_without_the_day_itself(snapshot: str, feats: pl.DataFrame) -> None:
    dsf = Lake().read(snapshot, "crsp", "dsf_v2").sort("permno", "dlycaldt")
    p, d = feats.drop_nulls("adv30").select("permno", "date").row(0)
    v = dsf.filter(pl.col("permno") == p)
    k = v["dlycaldt"].to_list().index(d)
    want = float(np.mean(v["dlyvol"].to_numpy()[k - 30 : k]))
    got = feats.filter((pl.col("permno") == p) & (pl.col("date") == d))["adv30"][0]
    assert got == pytest.approx(want, rel=1e-9)
    assert feats["adv30_lit"].drop_nulls().len() > 0


def test_volume_fraction_counts_the_opening_bucket(feats: pl.DataFrame) -> None:
    f1 = feats.filter(pl.col("bucket") == 1)["hist_stc_volume_frac"].drop_nulls()
    assert 0.5 < f1.median() < 0.97


def test_opening_bucket_without_midpoints_uses_the_opening_price() -> None:
    d = date(2025, 3, 3)
    bk = pl.DataFrame(
        {
            "permno": [1] * 13,
            "date": [d] * 13,
            "bucket": list(range(13)),
            "exec_bid": [10.0] * 13,
            "exec_ask": [10.0] * 13,
            "mid_open": [None] + [100.0 + k for k in range(12)],
            "mid_close": [None] + [101.0 + k for k in range(12)],
            "mid_high": [None] + [101.5 + k for k in range(12)],
            "mid_low": [None] + [99.5 + k for k in range(12)],
            "spread_bps": [None] + [5.0] * 12,
        }
    )
    opens = pl.DataFrame({"permno": [1], "date": [d], "open_px": [98.0]})
    p = sf.bucket_paths(bk, opens)
    assert p is not None
    r = {b: row for b, row in zip(p["bucket"], p.iter_rows(named=True), strict=True)}
    after1 = sum(math.log((101.0 + k) / (100.0 + k)) ** 2 for k in range(12))
    assert r[1]["rv_after"] == pytest.approx(after1)
    assert r[0]["rv_after"] == pytest.approx(after1 + math.log(100.0 / 98.0) ** 2)
    assert r[0]["spread_after"] == pytest.approx(5.0) and r[1]["vol_frac_after"] == pytest.approx(12 / 13)
    # without an opening price the 09:30 start has no path that day, rather than an understated one
    p2 = sf.bucket_paths(bk)
    assert p2 is not None and p2.filter(pl.col("bucket") == 0)["rv_after"].is_null().all()


def test_paths_need_midpoints() -> None:
    bk = pl.DataFrame(
        {"permno": [1], "date": [date(2025, 3, 3)], "bucket": [0], "exec_bid": [1.0], "exec_ask": [1.0]}
    )
    assert sf.bucket_paths(bk) is None


def _targets(feats: pl.DataFrame) -> pl.DataFrame:
    base = feats.drop_nulls("hist_stc_vol_bps").filter(pl.col("bucket").is_in([0, 12])).head(4)
    return pl.DataFrame(
        {
            "ticker": ["X"] * base.height,
            "mic": ["XNAS"] * base.height,
            "permno": base["permno"],
            "date": base["date"].cast(pl.Utf8),
            "start_bucket": base["bucket"],
            "start_min": (base["bucket"] * 30).clip(1, None),
            "side": ["BUY", "SELL"] * (base.height // 2),
            "pct_adv30_plan": [1.0] * base.height,
            "qty": base["adv30"] * 0.01,
            "adv30": base["adv30"],
            "is_bps": [3.0] * base.height,
            "crossing_bps": [2.0] * base.height,
            "drift_bps": [1.0] * base.height,
        }
    )


def test_read_targets_from_the_lab_zip_and_join(tmp_path, feats: pl.DataFrame) -> None:  # type: ignore[no-untyped-def]
    buf = io.BytesIO()
    _targets(feats).write_parquet(buf)
    z = tmp_path / "simp_tca_target.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("simp_tca_l3/tca_targets.parquet", buf.getvalue())
    t = sf.read_targets(z)
    assert t.schema["date"] == pl.Date and t.schema["permno"] == pl.Int64
    out = sf.dataset(t, feats)
    assert out.height == t.height and out["has_stc_history"].all()
    assert out["pct_adv30"].to_list() == pytest.approx([0.01] * out.height)
    assert out["adv30_plan"].to_list() == pytest.approx(out["adv30"].to_list())
    assert (out["is_over_vol"] - out["is_bps"] / out["hist_stc_vol_bps"]).abs().max() < 1e-12
    assert (out["participation_stc"] - out["qty"] / out["hist_stc_volume"]).abs().max() < 1e-12


def test_read_targets_rejects_a_zip_without_them(tmp_path) -> None:  # type: ignore[no-untyped-def]
    z = tmp_path / "other.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("x.txt", "nothing")
    with pytest.raises(LookupError):
        sf.read_targets(z)


def test_lab_plan_carries_adv30_and_venue_share(md, snapshot: str, feats: pl.DataFrame) -> None:  # type: ignore[no-untyped-def]
    lake = Lake()
    eligible = feats.filter((pl.col("bucket") == 1) & pl.col("hist_stc_vol_bps").is_not_null()).select(
        "permno", "date"
    )
    plan = sf.lab_plan(
        md,
        lake.read(snapshot, "derived", "security_map"),
        date(2026, 1, 15),
        date(2026, 3, 27),
        8,
        3,
        eligible,
        lake.read(snapshot, "derived", "venue_share"),
    )
    assert plan.height > 0 and {"ticker", "mic", "date", "permno", "adv30", "venue_share"} <= set(
        plan.columns
    )
    assert (plan.group_by("permno").len()["len"] == 3).all()
    # only eligible days, and names do not all share the same days
    assert plan.join(eligible, on=["permno", "date"], how="anti").height == 0
    assert plan["date"].n_unique() > 3
    vs = plan["venue_share"].drop_nulls()
    assert vs.len() > 0 and ((vs > 0) & (vs <= 1)).all()
    p, d, a = plan.select("permno", "date", "adv30").row(0)
    i, j = md.cal.index(d), int(np.flatnonzero(md.permnos == p)[0])
    v = md.volume[i - 30 : i, j]
    assert a == pytest.approx(round(float(v[np.isfinite(v)].mean())))
    got = feats.filter((pl.col("permno") == p) & (pl.col("date") == d) & (pl.col("bucket") == 1))["adv30"][0]
    assert a == pytest.approx(got, rel=1e-5)  # the plan sizes orders on the same ADV30 as the features'


def test_features_reject_30_minute_data_one_bucket_late(snapshot: str) -> None:
    class Late(Lake):
        def read(self, snap: str, source: str, dataset: str) -> pl.DataFrame:  # type: ignore[override]
            df = super().read(snap, source, dataset)
            if dataset != "book_30m":
                return df
            # what a pull before the stamp fix looks like: the pre-open as bucket 0, 15:30-16:00 lost
            pre = df.filter(pl.col("bucket") == 0).with_columns(
                (pl.col("exec_bid") * 0.01).alias("exec_bid"), (pl.col("exec_ask") * 0.01).alias("exec_ask")
            )
            rest = df.filter(pl.col("bucket") < 12).with_columns(pl.col("bucket") + 1)
            return pl.concat([pre, rest])

    with pytest.raises(LookupError, match="bucket-stamp fix"):
        sf.features(Late(), snapshot)
