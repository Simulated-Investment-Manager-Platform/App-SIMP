"""Fill-probability surfaces trained in the BMLL Data Lab (research/fill_model, notebook 03).

A surface is a table: one row per grid point of the model's inputs, with P(full fill by tau) and P(any fill by
tau) for tau in 1 / 10 / 60 / 300 s. ``register`` stores it in the lake under ``models/fill_surface/<sha256>``
(content-addressed, never overwritten) with a metadata file; runs pin the hash in their config, so a replay always
reads the same table. ``FillSurface.lookup`` interpolates it: exact match on side, book level and half hour,
multilinear in the other inputs (in log1p space when an axis spans more than 10x), inputs outside the grid clamped
to its edge and reported.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from simp.errors import DataMissingError

TAUS = (1, 10, 60, 300)
EXACT_AXES = ("side", "level", "half_hour")
OUTPUTS = tuple(f"p_{k}_{t}s" for k in ("full", "any") for t in TAUS)


def _root(lake_root: Path) -> Path:
    return lake_root / "models" / "fill_surface"


def _read_source(path: Path) -> tuple[bytes, dict[str, Any] | None]:
    """A surface Parquet, or notebook 03's zip (fill_surface_v*.parquet + model_card.json)."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if not n.startswith(("__MACOSX", ".ipynb_checkpoints"))]
            surf = sorted(
                n for n in names if Path(n).name.startswith("fill_surface_v") and n.endswith(".parquet")
            )
            if not surf:
                raise DataMissingError(f"{path}: no fill_surface_v*.parquet inside")
            card = next((n for n in names if Path(n).name == "model_card.json"), None)
            return z.read(surf[-1]), (json.loads(z.read(card)) if card else None)
    card_p = path.with_name("model_card.json")
    return path.read_bytes(), (json.loads(card_p.read_text()) if card_p.exists() else None)


def register(path: Path, lake_root: Path) -> str:
    raw, card = _read_source(path)
    df = pl.read_parquet(io.BytesIO(raw))
    if "p_full_60s" not in df.columns:
        raise ValueError(f"{path}: not a fill surface (no p_full_60s column)")
    FillSurface.from_frame(df)  # refuses anything that is not a full grid
    sha = hashlib.sha256(raw).hexdigest()
    d = _root(lake_root)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sha}.parquet").write_bytes(raw)
    meta = {
        "sha256": sha,
        "registered_at": datetime.now(UTC).isoformat(),
        "source": str(path),
        "rows": df.height,
        "inputs": [c for c in df.columns if not c.startswith("p_")],
        "outputs": [c for c in df.columns if c.startswith("p_")],
        "model_card": card,
    }
    (d / f"{sha}.json").write_text(json.dumps(meta, indent=1, default=str))
    return sha


def registered(lake_root: Path) -> list[dict[str, Any]]:
    d = _root(lake_root)
    if not d.exists():
        return []
    metas = [json.loads(p.read_text()) for p in d.glob("*.json")]
    return sorted(metas, key=lambda m: m["registered_at"])


def latest(lake_root: Path) -> str | None:
    r = registered(lake_root)
    return str(r[-1]["sha256"]) if r else None


@dataclass
class _Axis:
    name: str
    values: np.ndarray
    log: bool


@dataclass
class FillSurface:
    sha: str
    inputs: list[str]
    exact: dict[str, list[Any]]
    axes: list[_Axis]
    grid: np.ndarray  # shape: exact axes..., numeric axes..., len(outputs)
    outputs: list[str]
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, sha: str, lake_root: Path) -> FillSurface:
        p = _root(lake_root) / f"{sha}.parquet"
        if not p.exists():
            raise DataMissingError(
                f"fill surface {sha[:12]} is not registered in this lake: "
                "`simp data register-fill-surface <simp_fill_model.zip>`"
            )
        if hashlib.sha256(p.read_bytes()).hexdigest() != sha:
            raise DataMissingError(f"fill surface {sha[:12]} does not match its hash (file changed)")
        meta_p = p.with_suffix(".json")
        meta = json.loads(meta_p.read_text()) if meta_p.exists() else {}
        df = pl.read_parquet(p)
        return cls.from_frame(df, sha, meta)

    @classmethod
    def from_frame(cls, df: pl.DataFrame, sha: str = "", meta: dict[str, Any] | None = None) -> FillSurface:
        inputs = [c for c in df.columns if not c.startswith("p_")]
        outputs = [c for c in df.columns if c.startswith("p_")]
        exact_names = [c for c in inputs if c in EXACT_AXES]
        num_names = [c for c in inputs if c not in EXACT_AXES]
        exact = {c: sorted(df[c].unique().to_list()) for c in exact_names}
        axes = []
        for c in num_names:
            v = np.array(sorted(df[c].unique().to_list()), dtype=float)
            lo, hi = float(v.min()), float(v.max())
            axes.append(_Axis(c, v, log=lo >= 0 and (hi + 1) / (lo + 1) > 10))
        shape = [len(exact[c]) for c in exact_names] + [len(a.values) for a in axes] + [len(outputs)]
        grid = np.full(shape, np.nan, dtype=np.float64)
        idx = []
        for c in exact_names:
            pos = {v: k for k, v in enumerate(exact[c])}
            idx.append(np.array([pos[v] for v in df[c].to_list()]))
        for a in axes:
            idx.append(np.searchsorted(a.values, df[a.name].to_numpy().astype(float)))
        grid[tuple(idx)] = df.select(outputs).to_numpy().astype(float)
        if np.isnan(grid).any():
            raise ValueError("the surface is not a full grid (some input combinations are missing)")
        return cls(sha, inputs, exact, axes, grid, outputs, meta or {})

    def lookup(self, x: dict[str, Any]) -> tuple[dict[str, float], tuple[str, ...]]:
        """Outputs at ``x`` (one value per input). Returns (outputs, flags)."""
        flags: list[str] = []
        sub = self.grid
        for c, vals in self.exact.items():
            v = x[c]
            if v in vals:
                k = vals.index(v)
            else:  # nearest (level 6 -> 5, an hour past the grid -> its last half hour)
                k = int(np.argmin([abs(float(u) - float(v)) for u in vals])) if not isinstance(v, str) else 0
                flags.append(f"SURFACE_{c.upper()}_NEAREST")
            sub = sub[k]
        for a in self.axes:
            v = float(x[a.name])
            vv, grid_v = (math.log1p(max(v, 0.0)), np.log1p(a.values)) if a.log else (v, a.values)
            if vv <= grid_v[0] or vv >= grid_v[-1]:
                if vv < grid_v[0] - 1e-9 or vv > grid_v[-1] + 1e-9:
                    flags.append(f"SURFACE_{a.name.upper()}_CLAMPED")
                k = 0 if vv <= grid_v[0] else len(grid_v) - 1
                sub = sub[k]
                continue
            hi = int(np.searchsorted(grid_v, vv))
            w = (vv - grid_v[hi - 1]) / (grid_v[hi] - grid_v[hi - 1])
            sub = sub[hi - 1] * (1 - w) + sub[hi] * w
        return {o: float(sub[k]) for k, o in enumerate(self.outputs)}, tuple(flags)


def p_by(out: dict[str, float], kind: str, tau: float) -> float:
    """P(kind fill by tau) from the surface's knots: cumulative hazard -ln(1-p) linear in tau between knots
    (piecewise-constant hazard), 0 at tau = 0, extrapolated past the last knot with its hazard."""
    ts = [t for t in TAUS if f"p_{kind}_{t}s" in out]
    if not ts:
        raise KeyError(f"surface has no p_{kind}_* outputs")
    h = [0.0] + [-math.log(max(1.0 - min(out[f"p_{kind}_{t}s"], 1 - 1e-12), 1e-12)) for t in ts]
    knots = [0.0, *map(float, ts)]
    for k in range(len(h) - 1):  # cumulative hazard never falls
        h[k + 1] = max(h[k + 1], h[k])
    if tau >= knots[-1]:
        slope = (h[-1] - h[-2]) / (knots[-1] - knots[-2])
        hh = h[-1] + slope * (tau - knots[-1])
    else:
        hh = float(np.interp(tau, knots, h))
    return 1.0 - math.exp(-hh)


def time_of(out: dict[str, float], kind: str, u: float, horizon: float) -> float:
    """Inverse of ``p_by``: the time by which the fill probability reaches ``u`` (<= horizon)."""
    lo, hi = 0.0, horizon
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        if p_by(out, kind, mid) >= u:
            hi = mid
        else:
            lo = mid
    return hi


# --------------------------------------------------------------------------- Phase 4: simulator validation
VALIDATION_FILES = ("summary.csv", "calibration.csv", "by_name_level.csv", "validation_summary.json")


def _vroot(lake_root: Path) -> Path:
    return lake_root / "models" / "fill_validation"


def register_validation(path: Path, lake_root: Path) -> str:
    """Store notebook 04's results (simp_fill_validation.zip): the probes' simulated fills against each prediction."""
    with zipfile.ZipFile(path) as z:
        names = {
            Path(n).name: n for n in z.namelist() if not n.startswith(("__MACOSX", ".ipynb_checkpoints"))
        }
        if "summary.csv" not in names:
            raise DataMissingError(f"{path}: no summary.csv inside (is this notebook 04's zip?)")
        files = {f: z.read(names[f]) for f in VALIDATION_FILES if f in names}
    sha = hashlib.sha256(b"".join(files[f] for f in sorted(files))).hexdigest()
    d = _vroot(lake_root) / sha
    d.mkdir(parents=True, exist_ok=True)
    for f, raw in files.items():
        (d / f).write_bytes(raw)
    (d / "meta.json").write_text(
        json.dumps(
            {"sha256": sha, "registered_at": datetime.now(UTC).isoformat(), "source": str(path)}, indent=1
        )
    )
    return sha


def latest_validation(lake_root: Path) -> dict[str, Any] | None:
    root = _vroot(lake_root)
    metas = [json.loads(p.read_text()) for p in root.glob("*/meta.json")] if root.exists() else []
    if not metas:
        return None
    m = max(metas, key=lambda x: x["registered_at"])
    d = root / m["sha256"]
    out: dict[str, Any] = {**m}
    for f in ("summary.csv", "calibration.csv", "by_name_level.csv"):
        if (d / f).exists():
            out[f.removesuffix(".csv")] = pl.read_csv(d / f).to_dicts()
    if (d / "validation_summary.json").exists():
        out["verdict"] = json.loads((d / "validation_summary.json").read_text())
    return out
