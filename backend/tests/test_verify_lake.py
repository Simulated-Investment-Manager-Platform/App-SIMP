"""`simp data verify-lake`: what the server runs after copying the lake from cloud storage."""

from __future__ import annotations

import shutil
from pathlib import Path

from simp.data.lake.store import Lake


def test_check_files_finds_missing_and_changed_files(snapshot, tmp_path) -> None:  # type: ignore[no-untyped-def]
    root = tmp_path / "lake"
    shutil.copytree(Lake().root, root)
    lake = Lake(root)
    snapshots, files, bad = lake.check_files()
    assert snapshots >= 1 and files > 0 and bad == []

    rels = sorted(lake.manifest_for(snapshot, "crsp", "dsf_v2")["files"])
    (root / rels[0]).unlink()
    with (root / rels[1]).open("ab") as f:
        f.write(b"x")
    assert lake.check_files()[2] == sorted([rels[0], rels[1]])


def test_check_files_finds_a_missing_manifest(snapshot, tmp_path) -> None:  # type: ignore[no-untyped-def]
    root = tmp_path / "lake"
    shutil.copytree(Lake().root, root)
    lake = Lake(root)
    manifest: Path = (
        root / "_manifests/crsp/dsf_v2" / f"{lake.snapshot(snapshot)['manifests']['crsp/dsf_v2']}.json"
    )
    manifest.unlink()
    assert lake.check_files()[2] == [str(manifest.relative_to(root))]
