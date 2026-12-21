"""Kokoro-82M loopback adapter (Phase 6).

The adapter targets the authorized local service wrapper: ``GET /health``
returning ``{status, voices, busy}`` and ``POST /generate {text, voice, speed?}``
returning WAV bytes plus an ``X-Audio-Seconds`` duration header. OpenMusic never
bundles Kokoro weights or downloads them; when the service is absent the caller
must surface the honest install-hint state instead of silently switching to
mock speech.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import os
import struct
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit

import httpx

from openmusic.backends.acestep import _normalize_wav
from openmusic.backends.base import ProgressFn
from openmusic.backends.tts import TtsHealth, TtsRequest, TtsResult

T = TypeVar("T")

DEFAULT_KOKORO_URL = "http://127.0.0.1:8300"

KOKORO_TTS_INSTALL_HINT = (
    "Kokoro-82M is not installed or its local TTS service is not running. OpenMusic "
    "Studio never bundles Kokoro weights and never downloads them for you. Install the "
    "Apache-2.0 model and start the loopback service (GET /health), then set "
    "OPENMUSIC_KOKORO_URL if it is not http://127.0.0.1:8300. Or select the mock speech "
    "preview for clearly-labeled placeholder audio."
)

KOKORO_TTS_LOADING_HINT = (
    "Kokoro TTS service is still loading. Wait until GET /health reports status 'ok', "
    "then retry. OpenMusic Studio never switches to mock speech automatically."
)

_MAX_ERROR_DETAIL_CHARS = 500
_HEALTHY_STATES = frozenset({"ok", "ready", "healthy", "up", "running"})
_LOADING_STATES = frozenset(
    {"loading", "starting", "warming", "warming_up", "initializing", "queued"}
)
_KOKORO_LANGUAGES = {
    "a": "en-US",
    "b": "en-GB",
    "e": "es",
    "f": "fr",
    "h": "hi",
    "i": "it",
    "j": "ja",
    "p": "pt",
    "z": "zh",
}


def kokoro_url() -> str:
    return _kokoro_origin(os.environ.get("OPENMUSIC_KOKORO_URL", DEFAULT_KOKORO_URL))


def _kokoro_origin(value: str) -> str:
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
        raise ValueError("Invalid Kokoro TTS service port") from exc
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
        raise ValueError("OPENMUSIC_KOKORO_URL must be a local loopback HTTP(S) origin")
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


def _voice_language(voice_id: str) -> str:
    if not voice_id:
        return "en"
    return _KOKORO_LANGUAGES.get(voice_id[0].casefold(), "en")


def _voice_name(voice_id: str) -> str:
    parts = [part for part in voice_id.split("_") if part]
    if len(parts) > 1:
        return " ".join(part.capitalize() for part in parts[1:])
    return voice_id


def kokoro_voice_items(raw: Any) -> list[dict[str, Any]]:
    """Map the service voicepack list to the §19 voices shape without inventing data."""
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in raw:
        if isinstance(entry, str):
            voice_id = entry.strip()
            if not voice_id or voice_id in seen:
                continue
            seen.add(voice_id)
            items.append(
                {
                    "id": voice_id,
                    "name": _voice_name(voice_id),
                    "kind": "preset",
                    "language": _voice_language(voice_id),
                    "experimental": False,
                    "available": True,
                    "description": (
                        "Kokoro-82M voicepack voice served by the local loopback service."
                    ),
                }
            )
            continue
        if not isinstance(entry, dict):
            continue
        voice_id = entry.get("id") or entry.get("name")
        if not isinstance(voice_id, str) or not voice_id.strip():
            continue
        voice_id = voice_id.strip()
        if voice_id in seen:
            continue
        seen.add(voice_id)
        language = entry.get("language")
        name = entry.get("name")
        display_name = name.strip() if isinstance(name, str) and name.strip() else None
        display_language = language if isinstance(language, str) and language else None
        items.append(
            {
                "id": voice_id,
                "name": display_name or _voice_name(voice_id),
                "kind": "preset",
                "language": display_language or _voice_language(voice_id),
                "experimental": False,
                "available": True,
                "description": (
                    entry.get("description")
                    if isinstance(entry.get("description"), str) and entry.get("description")
                    else "Kokoro-82M voicepack voice served by the local loopback service."
                ),
            }
        )
    return items


def _text_implies_loading(text: str) -> bool:
    normalized = text.strip().casefold()
    if not normalized:
        return False
    if normalized in _LOADING_STATES:
        return True
    words = set(normalized.replace("-", " ").replace("_", " ").split())
    return bool(words & _LOADING_STATES)


def _loading_message_from_body(body: dict[str, Any]) -> str | None:
    for key in ("error", "message", "detail"):
        candidate = body.get(key)
        if isinstance(candidate, dict):
            candidate = candidate.get("message")
        if isinstance(candidate, str) and candidate.strip():
            if _text_implies_loading(candidate):
                return candidate.strip()
    return None


def _health_state(
    body: dict[str, Any],
) -> tuple[Literal["ok", "loading", "error"], str | None]:
    status = body.get("status") or body.get("state")
    if isinstance(status, str) and status.strip():
        normalized = status.strip().casefold()
        if normalized in _HEALTHY_STATES:
            return "ok", None
        if normalized in _LOADING_STATES:
            return "loading", f"Kokoro TTS service is {status.strip()}."
        detail = body.get("error") or body.get("message") or body.get("detail")
        if isinstance(detail, dict):
            detail = detail.get("message")
        return "error", (
            str(detail) if detail else f"Kokoro TTS service reported status '{status.strip()}'."
        )
    if body.get("ok") is True:
        return "ok", None
    if body.get("ok") is False:
        return "error", "Kokoro TTS service reported ok=false."
    loading_message = _loading_message_from_body(body)
    if loading_message is not None:
        return "loading", f"Kokoro TTS service is {loading_message}."
    if isinstance(body.get("voices"), list):
        return "ok", None
    return "error", "Kokoro TTS health response has no status."


class KokoroTtsBackend:
    """Adapter for the optional, user-installed Kokoro TTS loopback service."""

    name = "kokoro"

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
        self.base_url = _kokoro_origin(base_url if base_url is not None else kokoro_url())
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

    async def health(self) -> TtsHealth:
        try:
            async with self._client() as client:
                response = await client.get("/health", timeout=self.health_timeout_s)
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            return TtsHealth(
                status="unavailable",
                detail=f"Kokoro TTS service is unreachable at {self.base_url}: {exc}",
            )
        try:
            body = response.json()
        except ValueError:
            if not response.is_success:
                return TtsHealth(
                    status="error",
                    detail=(
                        f"Kokoro TTS service returned HTTP {response.status_code}: "
                        f"{_error_detail(response)}"
                    ),
                )
            return TtsHealth(
                status="error",
                detail="Kokoro TTS service returned an invalid JSON health response.",
            )
        if not isinstance(body, dict):
            if not response.is_success:
                return TtsHealth(
                    status="error",
                    detail=(
                        f"Kokoro TTS service returned HTTP {response.status_code}: "
                        f"{_error_detail(response)}"
                    ),
                )
            return TtsHealth(
                status="error",
                detail="Kokoro TTS service returned an invalid health response.",
            )
        status, detail = _health_state(body)
        if not response.is_success and status != "loading":
            return TtsHealth(
                status="error",
                detail=(
                    f"Kokoro TTS service returned HTTP {response.status_code}: "
                    f"{detail or _error_detail(response)}"
                ),
            )
        voices = body.get("voices")
        return TtsHealth(
            status=status,
            voices=list(voices) if isinstance(voices, list) else [],
            busy=body.get("busy") is True,
            detail=detail,
        )

    async def is_available(self) -> bool:
        return (await self.health()).status == "ok"

    def _payload(self, req: TtsRequest) -> dict[str, Any]:
        return {
            "text": req.text,
            "voice": req.voice,
            "speed": req.speed,
        }

    async def generate(self, req: TtsRequest, on_progress: ProgressFn) -> TtsResult:
        if self._cancel.is_set():
            raise asyncio.CancelledError
        await on_progress(2, "connecting")
        try:
            async with self._client() as client:
                await on_progress(5, "synthesizing")
                try:
                    response = await self._wait(
                        client.post("/generate", json=self._payload(req))
                    )
                except httpx.HTTPError as exc:
                    raise RuntimeError(
                        "The Kokoro TTS service is unavailable or returned an HTTP error "
                        f"at {self.base_url}: {exc}"
                    ) from exc
            if self._cancel.is_set():
                raise asyncio.CancelledError
            if not response.is_success:
                raise RuntimeError(
                    "The Kokoro TTS service rejected the request at "
                    f"{response.request.url} (HTTP {response.status_code}): "
                    f"{_error_detail(response)}"
                )
            try:
                audio, info = _normalize_wav(response.content)
            except (ValueError, struct.error, OverflowError) as exc:
                raise RuntimeError(
                    "The Kokoro TTS service returned invalid WAV audio"
                ) from exc
            if info.frames <= 0:
                raise RuntimeError("The Kokoro TTS service returned empty WAV audio")
            reported = _header_seconds(response)
            duration = reported if reported is not None else info.frames / info.sample_rate
            self.output_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.output_path.with_name(f"{self.output_path.name}.part")
            try:
                temporary.write_bytes(audio)
                if self._cancel.is_set():
                    raise asyncio.CancelledError
                temporary.replace(self.output_path)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
            await on_progress(95, "writing")
            await on_progress(100, "done")
            return TtsResult(
                output_path=str(self.output_path),
                duration_s=duration,
                sample_rate=info.sample_rate,
                channels=info.channels,
                metadata={
                    "service": "kokoro-loopback",
                    "mock_speech": False,
                    "mock": False,
                    "voice": req.voice,
                    "speed": req.speed,
                    "sample_rate": info.sample_rate,
                    "channels": info.channels,
                    "duration_s": duration,
                    "duration_source": (
                        "x-audio-seconds" if reported is not None else "wav-header"
                    ),
                },
            )
        except BaseException:
            self.output_path.unlink(missing_ok=True)
            self.output_path.with_name(f"{self.output_path.name}.part").unlink(
                missing_ok=True
            )
            raise


def _header_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("X-Audio-Seconds")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value
