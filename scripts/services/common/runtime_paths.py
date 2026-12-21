"""Shared path helpers for optional local MOSS / Kokoro loopback services."""

from __future__ import annotations

import os
from pathlib import Path

SERVICE_ENV = "OPENMUSIC_SERVICES_ROOT"


def services_base() -> Path:
    raw = os.environ.get(SERVICE_ENV)
    if raw:
        path = Path(raw).expanduser()
        path.mkdir(parents=True, exist_ok=True)
        return path.resolve()
    # Default: untracked directory next to the tracked service package (never committed).
    return (Path(__file__).resolve().parent.parent / "_runtime").resolve()


def service_root(name: str) -> Path:
    return services_base() / name


def hf_home(name: str) -> Path:
    return service_root(name) / "hf-home"


def venv_python_path(name: str) -> Path:
    if os.name == "nt":
        return service_root(name) / ".venv" / "Scripts" / "python.exe"
    return service_root(name) / ".venv" / "bin" / "python"