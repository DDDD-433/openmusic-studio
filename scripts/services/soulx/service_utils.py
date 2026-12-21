"""Self-contained paths, HF credential hygiene, loopback guards, and manifest checks."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import subprocess
from pathlib import Path
from typing import Any

SERVICE_NAME = "soulx"
SERVICE_ENV = "OPENMUSIC_SERVICES_ROOT"
_HF_TOKEN_VARS = (
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "HUGGINGFACEHUB_API_TOKEN",
)


def services_base() -> Path:
    """Return untracked root for external service runtimes (never committed)."""
    raw = os.environ.get(SERVICE_ENV)
    if raw:
        path = Path(raw).expanduser()
        path.mkdir(parents=True, exist_ok=True)
        return path.resolve()
    return (Path(__file__).resolve().parent.parent / "_runtime").resolve()


def service_root(name: str = SERVICE_NAME) -> Path:
    return services_base() / name


def hf_home(name: str = SERVICE_NAME) -> Path:
    return service_root(name) / "hf-home"


def repo_dir(name: str = SERVICE_NAME) -> Path:
    return service_root(name) / "SoulX-Singer"


def nltk_data_dir(name: str = SERVICE_NAME) -> Path:
    return service_root(name) / "nltk_data"


def pin_hf_runtime(cache_dir: Path, *, offline: bool = True) -> None:
    """Force HF cache location and strip implicit tokens."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    os.environ["HF_HOME"] = str(cache_dir.resolve())
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    if offline:
        os.environ["HF_HUB_OFFLINE"] = "1"
    for var in _HF_TOKEN_VARS:
        os.environ.pop(var, None)


def assert_loopback_host(host: str, *, env_name: str = "SOULX_HOST") -> str:
    """Require loopback-only bind host (127.0.0.1, ::1, or localhost)."""
    host = host.strip()
    if host.lower() == "localhost":
        return host
    try:
        addr = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(f"{env_name} must be a loopback address, got {host!r}") from exc
    if not addr.is_loopback:
        raise ValueError(
            f"{env_name} must bind loopback only (127.0.0.1/::1), got {host!r}"
        )
    return host


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_rel(root: Path, rel: str) -> Path | None:
    if not rel or not rel.strip():
        return None
    rel = rel.strip()
    if rel.startswith("/") or rel.startswith("\\"):
        return None
    if os.path.splitdrive(rel)[0]:
        return None
    if Path(rel).is_absolute():
        return None
    parts = Path(rel).parts
    if ".." in parts:
        return None
    candidate = (root / rel).resolve()
    root_resolved = root.resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    return candidate


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    target = path or (Path(__file__).resolve().parent / "manifest.json")
    return json.loads(target.read_text(encoding="utf-8"))


def verify_manifest(root: Path, manifest: dict[str, Any]) -> tuple[bool, list[str]]:
    """Verify pinned HF snapshot files, code checkout commit, and NLTK corpora."""
    errors: list[str] = []
    root = root.resolve()

    repo_id = manifest.get("repo_id", "")
    revision = manifest.get("revision", "")
    hub_dir = root / "hf-home" / "hub" / f"models--{repo_id.replace('/', '--')}"
    snap_dir = hub_dir / "snapshots" / revision
    if not revision or not snap_dir.is_dir():
        errors.append(f"missing HF snapshot for revision {revision}")
    else:
        for entry in manifest.get("files", []):
            rel = entry["path"]
            target = _safe_rel(snap_dir, rel)
            if target is None or not target.is_file():
                errors.append(f"missing weight file: {rel}")
                continue
            actual_bytes = target.stat().st_size
            expected_bytes = entry.get("bytes")
            if expected_bytes is not None and actual_bytes != expected_bytes:
                errors.append(
                    f"size mismatch for {rel}: expected {expected_bytes}, got {actual_bytes}"
                )
            expected_sha = entry.get("sha256")
            if expected_sha:
                actual_sha = sha256_file(target)
                if actual_sha != expected_sha:
                    errors.append(
                        f"sha256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}"
                    )

    code_path = root / "SoulX-Singer"
    expected_commit = manifest.get("code_revision")
    if not code_path.is_dir():
        errors.append("missing SoulX-Singer git checkout")
    else:
        if expected_commit and (code_path / ".git").exists():
            proc = subprocess.run(
                ["git", "-C", str(code_path), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            head = proc.stdout.strip()
            if proc.returncode != 0 or head != expected_commit:
                errors.append(
                    f"SoulX-Singer commit mismatch: expected {expected_commit}, got {head!r}"
                )
        for entry in manifest.get("code_files", []):
            rel = entry["path"]
            target = _safe_rel(code_path, rel)
            if target is None or not target.is_file():
                errors.append(f"missing upstream code asset: {rel}")
                continue
            actual_bytes = target.stat().st_size
            if entry.get("bytes") is not None and actual_bytes != entry["bytes"]:
                errors.append(
                    f"size mismatch for {rel}: expected {entry['bytes']}, got {actual_bytes}"
                )
            if entry.get("sha256"):
                actual_sha = sha256_file(target)
                if actual_sha != entry["sha256"]:
                    errors.append(
                        f"sha256 mismatch for {rel}: expected {entry['sha256']}, got {actual_sha}"
                    )

    nltk_dir = root / "nltk_data"
    if not (nltk_dir / "corpora" / "cmudict.zip").is_file() and not (
        nltk_dir / "corpora" / "cmudict"
    ).is_dir():
        errors.append("missing offline NLTK corpus: cmudict")
    has_tagger = any(
        [
            (nltk_dir / "taggers" / "averaged_perceptron_tagger.zip").is_file(),
            (nltk_dir / "taggers" / "averaged_perceptron_tagger").is_dir(),
            (nltk_dir / "taggers" / "averaged_perceptron_tagger_eng.zip").is_file(),
            (nltk_dir / "taggers" / "averaged_perceptron_tagger_eng").is_dir(),
        ]
    )
    if not has_tagger:
        errors.append("missing offline NLTK tagger: averaged_perceptron_tagger")

    return len(errors) == 0, errors


def resolve_snapshot_dir(root: Path, manifest: dict[str, Any]) -> Path:
    """Resolve and verify the pinned HF snapshot directory path."""
    repo_id = manifest["repo_id"]
    revision = manifest["revision"]
    snap_dir = (
        root.resolve()
        / "hf-home"
        / "hub"
        / f"models--{repo_id.replace('/', '--')}"
        / "snapshots"
        / revision
    )
    if not snap_dir.is_dir():
        raise FileNotFoundError(
            f"SoulX-Singer HF snapshot not found at {snap_dir}; run install.ps1 -DownloadWeights"
        )
    return snap_dir
