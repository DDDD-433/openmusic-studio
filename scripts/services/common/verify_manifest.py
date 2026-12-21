"""Offline SHA-256 verification against a service manifest.json."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

G2P_MANIFEST_FIELD = "g2p_installed_manifest_sha256"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def g2p_tree_digest(site_packages: Path, package_name: str) -> str:
    """Match Phase 6 `make_g2p_manifest.py` catalog digest for en_core_web_sm."""
    pkg = site_packages / package_name
    if not pkg.is_dir():
        raise FileNotFoundError(f"missing G2P package dir: {pkg}")
    rows: list[tuple[str, int, str]] = []
    for dirpath, _dirs, names in os.walk(pkg):
        for name in sorted(names):
            path = Path(dirpath) / name
            rel = str(path.relative_to(pkg)).replace("\\", "/")
            file_hash = hashlib.sha256()
            with path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    file_hash.update(chunk)
            rows.append((rel, path.stat().st_size, file_hash.hexdigest()))
    rows.sort(key=lambda r: r[0])
    catalog = hashlib.sha256()
    for rel, size, sha in rows:
        catalog.update(f"{rel}\0{size}\0{sha}\n".encode())
    return catalog.hexdigest()


def load_manifest(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _safe_rel(root: Path, rel: str) -> Path | None:
    if not rel or rel.startswith("/") or rel.startswith("\\"):
        return None
    if len(rel) >= 2 and rel[1] == ":" and (len(rel) == 2 or rel[2] not in "/\\"):
        return None
    parts = Path(rel).parts
    if ".." in parts:
        return None
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return candidate


def verify_tree(root: Path, manifest: dict[str, Any]) -> tuple[bool, list[str]]:
    errors: list[str] = []
    root = root.resolve()
    revision = manifest.get("revision")
    if revision:
        snap = root / "hf-home" / "hub" / f"models--{manifest['repo_id'].replace('/', '--')}"
        snap_dirs = sorted(snap.glob("snapshots/*")) if snap.is_dir() else []
        if not snap_dirs:
            errors.append(f"missing HF snapshot for revision {revision}")
        else:
            found_names = {p.name for p in snap_dirs}
            if revision not in found_names:
                errors.append(
                    f"snapshot revision mismatch: expected {revision}, got {sorted(found_names)}"
                )

    for entry in manifest.get("files", []):
        rel = entry["path"]
        expected = entry.get("sha256")
        expected_bytes = entry.get("bytes")
        safe = _safe_rel(root, rel)
        if safe is None:
            errors.append(f"unsafe manifest path: {rel}")
            continue
        candidates: list[Path] = []
        if revision:
            repo_seg = f"models--{manifest['repo_id'].replace('/', '--')}"
            snap_path = root / "hf-home" / "hub" / repo_seg / "snapshots" / revision / rel
            candidates.append(snap_path)
        else:
            candidates.append(safe)
        target = next((p for p in candidates if p.is_file()), None)
        if target is None:
            errors.append(f"missing file: {rel}")
            continue
        size = target.stat().st_size
        if expected_bytes is not None and size != expected_bytes:
            errors.append(f"size mismatch {rel}: expected {expected_bytes}, got {size}")
        if expected:
            got = sha256_file(target)
            if got != expected:
                errors.append(f"sha256 mismatch {rel}: expected {expected}, got {got}")
    return not errors, errors


def verify_g2p_package(runtime_root: Path, manifest: dict[str, Any]) -> tuple[bool, list[str]]:
    errors: list[str] = []
    g2p = manifest.get("g2p_model")
    expected = manifest.get(G2P_MANIFEST_FIELD) or (g2p or {}).get("installed_manifest_sha256")
    if not g2p or not expected:
        return True, errors
    site_packages = runtime_root / ".venv" / "Lib" / "site-packages"
    pkg = g2p.get("package", "en_core_web_sm")
    try:
        got = g2p_tree_digest(site_packages, pkg)
    except OSError as exc:
        errors.append(f"g2p verify failed: {exc}")
        return False, errors
    if got != expected:
        errors.append(f"g2p manifest_sha256 mismatch: expected {expected}, got {got}")
    return not errors, errors


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if len(argv) != 2:
        print("usage: verify_manifest.py <manifest.json> <runtime_root>", file=sys.stderr)
        return 2
    manifest_path = Path(argv[0])
    runtime_root = Path(argv[1])
    manifest = load_manifest(manifest_path)
    ok, errors = verify_tree(runtime_root, manifest)
    g2p_ok, g2p_errors = verify_g2p_package(runtime_root, manifest)
    ok = ok and g2p_ok
    errors.extend(g2p_errors)
    if ok:
        print("VERIFY_OK", manifest.get("name", manifest_path.stem))
        return 0
    for line in errors:
        print(line, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())