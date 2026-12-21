"""MOSS-SoundEffect loopback adapter (Phase 5).

The adapter targets the authorized local service wrapper documented in the
Phase 5 packet: ``GET /health`` plus ``POST /generate {prompt, seconds,
steps?, cfg_scale?}`` returning WAV bytes. OpenMusic never bundles MOSS
weights or downloads them; when the service is absent the caller must show the
honest not-installed state instead of silently switching to mock audio.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import struct
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx

from openmusic.backends.acestep import _normalize_wav
from openmusic.backends.base import ProgressFn
from openmusic.backends.sfx import SfxRequest, SfxResult, SfxResultVariant, variant_paths

T = TypeVar("T")

DEFAULT_MOSS_SFX_URL = "http://127.0.0.1:8765"

MOSS_SFX_INSTALL_HINT = (
    "MOSS-SoundEffect is not installed or its local service is not running. OpenMusic "
    "Studio never bundles MOSS weights and never downloads them for you. Install the "
    "Apache-2.0 model and start the loopback service (GET /health), then set "
    "OPENMUSIC_MOSS_URL if it is not http://127.0.0.1:8765. Or select the mock SFX "
    "backend for a clearly-labeled preview."
)

_MAX_ERROR_DETAIL_CHARS = 500
_HEALTHY_STATES = frozenset({"ok", "ready", "healthy", "up"})


def moss_sfx_url() -> str:
    return _moss_origin(os.environ.get("OPENMUSIC_MOSS_URL", DEFAULT_MOSS_SFX_URL))


def _moss_origin(value: str) -> str:
    parsed = urlsplit(value)
    host = parsed.hostname
    try:
        allowed_host = host == "localhost" or bool(
            host and ipaddress.ip_address(host).is_loopback
        )
    except ValueError:
        allowed_host = False
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid MOSS SFX service port") from exc
    if (
        parsed.scheme not in ("http", "https")
        or not allowed_host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError("OPENMUSIC_MOSS_URL must be a local loopback HTTP(S) origin")
    return value.rstrip("/")


def _error_detail(response: httpx.Response) -> str:
    try:
        body: Any = response.json()
    except ValueError:
        detail = response.text.strip()
    else:
        if isinstance(body, dict):
            candidate = body.get("error") or body.get("message") or body.get("detail")
            if isinstance(candidate, dict):
                candidate = candidate.get("message")
            detail = str(candidate) if candidate else json.dumps(body, ensure_ascii=True)
        elif isinstance(body, str):
            detail = body.strip()
        else:
            detail = json.dumps(body, ensure_ascii=True)
    detail = detail or response.reason_phrase or "no error detail"
    if len(detail) > _MAX_ERROR_DETAIL_CHARS:
        detail = detail[:_MAX_ERROR_DETAIL_CHARS].rstrip() + "..."
    return detail


def _health_body_ok(body: Any) -> bool:
    """Accept the common loopback health shapes without overstating readiness."""
    if not isinstance(body, dict):
        return True
    if body.get("ok") is False:
        return False
    if body.get("error") or body.get("detail"):
        return False
    code = body.get("code")
    if code is not None and str(code) not in {"200", "ok"}:
        return False
    for candidate in (body.get("status"), body.get("state")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip().casefold() in _HEALTHY_STATES
    data = body.get("data")
    if isinstance(data, dict):
        if data.get("ok") is False:
            return False
        for candidate in (data.get("status"), data.get("state")):
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip().casefold() in _HEALTHY_STATES
    return True


class MossSfxBackend:
    """Adapter for the optional, user-installed MOSS SFX loopback service."""

    name = "moss"

    def __init__(
        self,
        output_path: Path,
        base_url: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        request_timeout_s: float = 300.0,
        health_timeout_s: float = 3.0,
    ) -> None:
        self.output_path = output_path
        self.base_url = _moss_origin(base_url if base_url is not None else moss_sfx_url())
        self.transport = transport
        self.request_timeout_s = request_timeout_s
        self.health_timeout_s = health_timeout_s
        self._cancel = asyncio.Event()

    async def cancel(self) -> None:
        self._cancel.set()

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            transport=self.transport,
            timeout=self.request_timeout_s,
            follow_redirects=False,
            trust_env=False,
        )

    async def _wait(self, awaitable: Awaitable[T]) -> T:
        if self._cancel.is_set():
            if hasattr(awaitable, "close"):
                awaitable.close()
            raise asyncio.CancelledError
        task = asyncio.ensure_future(awaitable)
        cancelled = asyncio.create_task(self._cancel.wait())
        try:
            done, _ = await asyncio.wait(
                {task, cancelled}, return_when=asyncio.FIRST_COMPLETED
            )
            if cancelled in done:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise asyncio.CancelledError
            return task.result()
        finally:
            cancelled.cancel()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, cancelled, return_exceptions=True)

    async def is_available(self) -> bool:
        try:
            async with self._client() as client:
                response = await client.get("/health", timeout=self.health_timeout_s)
                if not response.is_success:
                    return False
                if not response.content:
                    return True
                try:
                    body = response.json()
                except ValueError:
                    return True
                return _health_body_ok(body)
        except (httpx.HTTPError, ValueError, AttributeError):
            return False

    def _payload(self, req: SfxRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "prompt": req.prompt,
            "seconds": req.duration_s,
        }
        if req.steps is not None:
            payload["steps"] = req.steps
        if req.cfg_scale is not None:
            payload["cfg_scale"] = req.cfg_scale
        return payload

    async def generate(self, req: SfxRequest, on_progress: ProgressFn) -> SfxResult:
        if req.variants < 1:
            raise RuntimeError("Variant count must be at least 1")
        if self._cancel.is_set():
            raise asyncio.CancelledError
        paths = variant_paths(self.output_path, req.variants)
        payload = self._payload(req)
        variants: list[SfxResultVariant] = []
        await on_progress(2, "connecting")
        try:
            async with self._client() as client:
                for index, path in enumerate(paths):
                    if self._cancel.is_set():
                        raise asyncio.CancelledError
                    start_pct = 3 + int(90 * index / req.variants)
                    end_pct = 3 + int(90 * (index + 1) / req.variants)
                    await on_progress(start_pct, "generating")
                    try:
                        response = await self._wait(
                            client.post("/generate", json=payload)
                        )
                    except httpx.HTTPError as exc:
                        raise RuntimeError(
                            "The MOSS SFX service is unavailable or returned an HTTP "
                            f"error at {self.base_url}: {exc}"
                        ) from exc
                    if not response.is_success:
                        raise RuntimeError(
                            "The MOSS SFX service rejected the request at "
                            f"{response.request.url} (HTTP {response.status_code}): "
                            f"{_error_detail(response)}"
                        )
                    try:
                        audio, info = _normalize_wav(response.content)
                    except (ValueError, struct.error, OverflowError) as exc:
                        raise RuntimeError(
                            "The MOSS SFX service returned invalid WAV audio"
                        ) from exc
                    if info.frames <= 0:
                        raise RuntimeError(
                            "The MOSS SFX service returned empty WAV audio"
                        )
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temporary = path.with_name(f"{path.name}.part")
                    try:
                        temporary.write_bytes(audio)
                        if self._cancel.is_set():
                            raise asyncio.CancelledError
                        temporary.replace(path)
                    except BaseException:
                        temporary.unlink(missing_ok=True)
                        raise
                    duration = info.frames / info.sample_rate
                    variants.append(
                        SfxResultVariant(
                            output_path=str(path),
                            duration_s=duration,
                            seed=None,
                            metadata={
                                "service": "moss-loopback",
                                "mock_sfx": False,
                                "mock": False,
                                "sample_rate": info.sample_rate,
                                "channels": info.channels,
                            },
                        )
                    )
                    await on_progress(end_pct, "rendering")
            await on_progress(100, "done")
        except BaseException:
            self._discard(paths)
            raise
        primary = variants[0]
        return SfxResult(
            output_path=primary.output_path,
            duration_s=primary.duration_s,
            sample_rate=primary.metadata["sample_rate"],
            channels=primary.metadata["channels"],
            seed=primary.seed,
            metadata=primary.metadata,
            variants=variants if len(variants) > 1 else [],
        )

    @staticmethod
    def _discard(paths: list[Path]) -> None:
        for path in paths:
            path.unlink(missing_ok=True)
            path.with_name(f"{path.name}.part").unlink(missing_ok=True)
