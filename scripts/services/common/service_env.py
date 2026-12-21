"""HF credential hygiene and loopback binding guards for local service scripts."""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path

_HF_TOKEN_VARS = (
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "HUGGINGFACEHUB_API_TOKEN",
)


def pin_hf_runtime(hf_home: Path, *, offline: bool = True) -> None:
    """Force HF cache location and strip implicit tokens (never use setdefault)."""
    hf_home.mkdir(parents=True, exist_ok=True)
    os.environ["HF_HOME"] = str(hf_home.resolve())
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    if offline:
        os.environ["HF_HUB_OFFLINE"] = "1"
    for var in _HF_TOKEN_VARS:
        os.environ.pop(var, None)


def pin_hf_snapshot_ref(repo_id: str, revision: str) -> None:
    """Point refs/main at a pinned snapshot so offline hub lookups defaulting to main work."""
    revision = revision.strip()
    if not revision:
        raise ValueError("revision must be non-empty")
    hf_raw = os.environ.get("HF_HOME")
    if not hf_raw:
        raise ValueError("HF_HOME must be set before pin_hf_snapshot_ref")
    refs_dir = (
        Path(hf_raw).resolve()
        / "hub"
        / f"models--{repo_id.replace('/', '--')}"
        / "refs"
    )
    refs_dir.mkdir(parents=True, exist_ok=True)
    (refs_dir / "main").write_bytes(revision.encode("ascii"))


def assert_loopback_host(host: str, *, env_name: str = "HOST") -> str:
    host = host.strip()
    if host.lower() == "localhost":
        return host
    try:
        addr = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(f"{env_name} must be a loopback address, got {host!r}") from exc
    if not addr.is_loopback:
        raise ValueError(f"{env_name} must bind loopback only (127.0.0.1/::1), got {host!r}")
    return host


def apply_misaki_espeak_stub() -> None:
    """Prevent GPLv3 espeak-ng load during Kokoro install/download (see REAL-SERVICES.md)."""
    import sys
    import types

    stub = types.ModuleType("misaki.espeak")

    class _NoEspeakFallback:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("espeak-ng fallback disabled by wrapper (GPL hygiene)")

    stub.EspeakFallback = _NoEspeakFallback
    sys.modules["misaki.espeak"] = stub