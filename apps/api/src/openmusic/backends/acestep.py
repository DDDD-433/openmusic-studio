"""Local ACE-Step API adapter. Cancellation stops local work, not the upstream task."""

import array
import asyncio
import ipaddress
import json
import math
import struct
import sys
import time
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, NamedTuple, TypeVar
from urllib.parse import parse_qs, urlsplit

import httpx

from openmusic.backends.base import MusicRequest, MusicResult, MusicResultVariant, ProgressFn

T = TypeVar("T")

_WAV_FORMAT_PCM = 1
_WAV_FORMAT_IEEE_FLOAT = 3
_WAV_PCM_BITS = {8, 16, 24, 32}

# ACE-Step returns this exact shape for a task id it no longer knows about.
_MISSING_TASK_PROGRESS_FIELDS = (
    "create_time",
    "progress_text",
    "queue_position",
    "progress",
    "started_at",
)
_MISSING_TASK_POLL_LIMIT = 3

# These tasks send their source audio as a multipart upload instead of a path.
_REFERENCE_TASKS = frozenset({"cover", "repaint", "extend"})
_MAX_ERROR_DETAIL_CHARS = 500


class _WavInfo(NamedTuple):
    format_tag: int
    channels: int
    sample_rate: int
    frames: int
    data_offset: int
    data_size: int


def _wav_info(data: bytes) -> _WavInfo:
    """Validate a RIFF/WAVE container and describe its audio payload."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a RIFF/WAVE file")
    riff_size = struct.unpack_from("<I", data, 4)[0]
    if riff_size < 4 or riff_size + 8 > len(data):
        raise ValueError("truncated RIFF container")
    fmt: tuple[int, int, int, int, int, int] | None = None
    data_offset = data_size = -1
    position = 12
    while position + 8 <= len(data):
        chunk_id = data[position : position + 4]
        size = struct.unpack_from("<I", data, position + 4)[0]
        body = position + 8
        if body + size > len(data):
            raise ValueError("chunk exceeds file bounds")
        if chunk_id == b"fmt ":
            if fmt is not None or size < 16:
                raise ValueError("invalid fmt chunk")
            fmt = struct.unpack_from("<HHIIHH", data, body)
        elif chunk_id == b"data":
            if data_offset >= 0:
                raise ValueError("duplicate data chunk")
            data_offset, data_size = body, size
        position = body + size + (size & 1)
    if fmt is None or data_offset < 0:
        raise ValueError("missing fmt or data chunk")
    format_tag, channels, sample_rate, _byte_rate, block_align, bits = fmt
    if format_tag == _WAV_FORMAT_IEEE_FLOAT:
        if bits != 32:
            raise ValueError("unsupported IEEE float sample width")
    elif format_tag == _WAV_FORMAT_PCM:
        if bits not in _WAV_PCM_BITS:
            raise ValueError("unsupported PCM sample width")
    else:
        raise ValueError(f"unsupported WAV format tag {format_tag}")
    if not channels or not sample_rate or not bits:
        raise ValueError("invalid WAV audio parameters")
    frame_size = channels * (bits // 8)
    if block_align != frame_size:
        raise ValueError("invalid WAV block alignment")
    if data_size <= 0 or data_size % frame_size:
        raise ValueError("invalid WAV data size")
    return _WavInfo(
        format_tag=format_tag,
        channels=channels,
        sample_rate=sample_rate,
        frames=data_size // frame_size,
        data_offset=data_offset,
        data_size=data_size,
    )


def _float_to_int16(value: float) -> int:
    if value != value:  # NaN
        return 0
    if value <= -1.0:
        return -32768
    if value >= 1.0:
        return 32767
    scaled = int(round(value * 32768.0))
    return -32768 if scaled < -32768 else 32767 if scaled > 32767 else scaled


def _normalize_wav(data: bytes) -> tuple[bytes, _WavInfo]:
    """Return browser-safe WAV bytes plus their payload description.

    IEEE-float WAV is converted to 16-bit PCM; standard PCM is kept byte-for-byte.
    """
    info = _wav_info(data)
    if info.format_tag == _WAV_FORMAT_PCM:
        return data, info
    samples = array.array("f")
    samples.frombytes(data[info.data_offset : info.data_offset + info.data_size])
    if sys.byteorder != "little":
        samples.byteswap()
    pcm = array.array("h", (_float_to_int16(sample) for sample in samples))
    if sys.byteorder != "little":
        pcm.byteswap()
    payload = pcm.tobytes()
    block_align = info.channels * 2
    header = b"fmt " + struct.pack(
        "<IHHIIHH",
        16,
        _WAV_FORMAT_PCM,
        info.channels,
        info.sample_rate,
        info.sample_rate * block_align,
        block_align,
        16,
    )
    body = header + b"data" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WAVE" + body, info


def _local_url(value: str) -> str:
    parsed = urlsplit(value)
    host = parsed.hostname
    try:
        allowed_host = host == "localhost" or bool(host and ipaddress.ip_address(host).is_loopback)
    except ValueError:
        allowed_host = False
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid ACE-Step API port") from exc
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
        raise ValueError("ACE-Step API URL must be a local loopback HTTP(S) origin")
    return value.rstrip("/")


def _audio_query(value: Any, base_url: str) -> str:
    if not isinstance(value, str):
        raise RuntimeError("ACE-Step result does not contain an audio URL")
    parsed = urlsplit(value)
    base = urlsplit(base_url)
    if parsed.scheme or parsed.netloc:
        if (parsed.scheme, parsed.hostname, parsed.port) != (base.scheme, base.hostname, base.port):
            raise RuntimeError("ACE-Step returned an audio URL outside the configured local server")
    if parsed.path != "/v1/audio" or parsed.fragment:
        raise RuntimeError("ACE-Step returned an invalid audio endpoint")
    query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
    if set(query) != {"path"} or len(query["path"]) != 1 or not query["path"][0]:
        raise RuntimeError("ACE-Step returned an invalid audio path")
    return query["path"][0]


def _looks_like_missing_task(item: dict[str, Any], task_id: str) -> bool:
    """Match the upstream shape for an unknown or evicted task id.

    ACE-Step replies ``{"task_id": id, "result": "[]", "status": 0}`` when
    neither the local cache nor the store has the task. A genuinely queued or
    running task carries progress metadata, so its presence keeps it alive.
    """
    if item.get("status") != 0 or item.get("result") != "[]":
        return False
    if any(field in item for field in _MISSING_TASK_PROGRESS_FIELDS):
        return False
    returned_id = item.get("task_id")
    return returned_id is None or returned_id == task_id


def _error_detail(body: Any) -> str | None:
    """Extract the useful error text from a FastAPI or ACE-Step wrapper body."""
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        if detail is not None:
            return json.dumps(detail, ensure_ascii=True)
        error = body.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
        if isinstance(error, dict):
            message = error.get("message") or error.get("detail")
            if isinstance(message, str) and message.strip():
                return message.strip()
            if error:
                return json.dumps(error, ensure_ascii=True)
        elif error is not None:
            return str(error)
        message = body.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        if body:
            return json.dumps(body, ensure_ascii=True)
        return None
    if isinstance(body, str) and body.strip():
        return body.strip()
    if body is not None:
        return json.dumps(body, ensure_ascii=True)
    return None


def _http_error(response: httpx.Response) -> RuntimeError:
    """Turn a non-success response into an error that keeps its upstream detail."""
    try:
        parsed: Any = response.json()
    except ValueError:
        detail = response.text.strip()
    else:
        detail = _error_detail(parsed) or ""
    if len(detail) > _MAX_ERROR_DETAIL_CHARS:
        detail = detail[:_MAX_ERROR_DETAIL_CHARS].rstrip() + "..."
    detail = detail or response.reason_phrase or "no error detail"
    return RuntimeError(
        f"ACE-Step rejected the request at {response.request.url} "
        f"(HTTP {response.status_code}): {detail}"
    )


def _read_reference_audio(req: MusicRequest) -> bytes:
    """Read the validated local source audio before any network request."""
    path = Path(req.reference_audio_path or "")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"ACE-Step reference audio could not be read at {path}: {exc}") from exc


def _payload(req: MusicRequest) -> dict[str, Any]:
    if req.task == "extend" and (not req.model or not req.model.lower().endswith("-base")):
        raise ValueError("Extend requires an explicitly selected ACE-Step base model")
    if req.task in _REFERENCE_TASKS and not req.reference_audio_path:
        raise ValueError(f"{req.task.capitalize()} requires a reference audio path")
    task = {"instrumental": "text2music", "extend": "complete"}.get(req.task, req.task)
    result: dict[str, Any] = {
        "prompt": req.prompt,
        "audio_duration": req.duration_s,
        "audio_format": "wav",
        "batch_size": req.variants,
        "task_type": task,
    }
    if req.lyrics is not None:
        result["lyrics"] = req.lyrics
    if req.task == "instrumental":
        result["lyrics"] = "[Instrumental]"
    if req.bpm is not None:
        result["bpm"] = req.bpm
    if req.key is not None:
        result["key_scale"] = req.key
    if req.seed is not None:
        result.update(seed=req.seed, use_random_seed=False)
    if req.model:
        result["model"] = req.model
    if req.task in {"text2music", "instrumental", "extend"}:
        result["thinking"] = req.thinking
    if req.task in _REFERENCE_TASKS:
        result["src_audio_path"] = req.reference_audio_path
    if req.task == "cover":
        result["audio_cover_strength"] = req.audio_cover_strength
    if req.task == "repaint":
        if req.repaint_start_s is None or req.repaint_end_s is None:
            raise ValueError("Repaint requires a start and end time")
        result.update(
            repainting_start=req.repaint_start_s,
            repainting_end=req.repaint_end_s,
            chunk_mask_mode="explicit",
        )
    if req.task == "extend":
        result["instruction"] = req.prompt
    return result


class AcestepBackend:
    name = "acestep"

    def __init__(
        self,
        output_path: Path,
        base_url: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        poll_interval: float = 1.0,
        poll_timeout_s: float | None = 1800.0,
    ) -> None:
        self.output_path = output_path
        self.base_url = _local_url(base_url)
        self.transport = transport
        self.poll_interval = poll_interval
        self.poll_timeout_s = poll_timeout_s
        self._cancel = asyncio.Event()

    async def cancel(self) -> None:
        self._cancel.set()

    def _output_paths(self, count: int) -> list[Path]:
        paths = [self.output_path]
        for index in range(1, count):
            paths.append(
                self.output_path.with_name(
                    f"{self.output_path.stem}.variant-{index}{self.output_path.suffix}"
                )
            )
        return paths

    def _discard(self, count: int) -> None:
        for path in self._output_paths(max(1, count)):
            path.unlink(missing_ok=True)

    async def _wait(self, awaitable: Awaitable[T]) -> T:
        if self._cancel.is_set():
            if hasattr(awaitable, "close"):
                awaitable.close()
            raise asyncio.CancelledError
        task = asyncio.ensure_future(awaitable)
        cancelled = asyncio.create_task(self._cancel.wait())
        try:
            done, _ = await asyncio.wait({task, cancelled}, return_when=asyncio.FIRST_COMPLETED)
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

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            transport=self.transport,
            timeout=30,
            follow_redirects=False,
            trust_env=False,
        )

    async def _submit_release_task(
        self,
        client: httpx.AsyncClient,
        payload: dict[str, Any],
        reference_audio: bytes | None,
    ) -> httpx.Response:
        if reference_audio is None:
            return await self._wait(client.post("/release_task", json=payload))
        data = {key: value for key, value in payload.items() if key != "src_audio_path"}
        return await self._wait(
            client.post(
                "/release_task",
                data=data,
                files={"ctx_audio": ("reference.wav", reference_audio, "audio/wav")},
            )
        )

    async def is_available(self) -> bool:
        try:
            async with self._client() as client:
                response = await client.get("/health", timeout=3.0)
                response.raise_for_status()
                body = response.json()
                return body.get("code", 200) == 200 and body.get("data", {}).get("status") == "ok"
        except (httpx.HTTPError, ValueError, AttributeError):
            return False

    async def _json(self, response: httpx.Response) -> dict[str, Any]:
        if not response.is_success:
            raise _http_error(response)
        body = response.json()
        if not isinstance(body, dict) or body.get("code", 200) != 200 or body.get("error"):
            message = body.get("error") if isinstance(body, dict) else None
            raise RuntimeError(f"ACE-Step returned an error: {message or 'invalid response'}")
        return body

    async def generate(self, req: MusicRequest, on_progress: ProgressFn) -> MusicResult:
        payload = _payload(req)
        reference_audio = _read_reference_audio(req) if req.task in _REFERENCE_TASKS else None
        started = time.monotonic()
        try:
            async with self._client() as client:
                await on_progress(0, "queued")
                response = await self._submit_release_task(client, payload, reference_audio)
                body = await self._json(response)
                task_id = body.get("data", {}).get("task_id")
                if not isinstance(task_id, str) or not task_id:
                    raise RuntimeError("ACE-Step did not return a task ID")
                average: float | None = None
                missing_polls = 0
                try:
                    stats_response = await self._wait(client.get("/v1/stats"))
                    stats = await self._json(stats_response)
                    raw_average = stats.get("data", {}).get("avg_job_seconds")
                    if (
                        isinstance(raw_average, (int, float))
                        and math.isfinite(raw_average)
                        and raw_average > 0
                    ):
                        average = float(raw_average)
                except (httpx.HTTPError, ValueError, AttributeError, RuntimeError):
                    pass
                while True:
                    response = await self._wait(
                        client.post("/query_result", json={"task_id_list": [task_id]})
                    )
                    result = (await self._json(response)).get("data")
                    if (
                        not isinstance(result, list)
                        or not result
                        or not isinstance(result[0], dict)
                    ):
                        raise RuntimeError("ACE-Step returned an invalid task status")
                    item = result[0]
                    status = item.get("status")
                    if status == 1:
                        raw = item.get("result")
                        try:
                            entries = json.loads(raw) if isinstance(raw, str) else None
                        except json.JSONDecodeError as exc:
                            self._discard(req.variants)
                            raise RuntimeError("ACE-Step returned invalid result JSON") from exc
                        if (
                            not isinstance(entries, list)
                            or not entries
                            or not all(isinstance(entry, dict) for entry in entries)
                        ):
                            self._discard(req.variants)
                            raise RuntimeError("ACE-Step returned no audio results")
                        if len(entries) != req.variants:
                            self._discard(req.variants)
                            raise RuntimeError(
                                f"ACE-Step returned {len(entries)} result(s) for "
                                f"{req.variants} requested variant(s)"
                            )
                        for entry in entries:
                            actual_model = entry.get("dit_model")
                            if req.model and actual_model != req.model:
                                self._discard(req.variants)
                                shown = (
                                    actual_model
                                    if isinstance(actual_model, str) and actual_model
                                    else "unknown"
                                )
                                raise RuntimeError(
                                    f"ACE-Step used model '{shown}' instead of requested "
                                    f"'{req.model}'"
                                )
                        paths = self._output_paths(req.variants)
                        variants: list[MusicResultVariant] = []
                        rate = channels = 0
                        reported = False
                        try:
                            for entry, path in zip(entries, paths, strict=True):
                                audio_path = _audio_query(entry.get("file"), self.base_url)
                                if not reported:
                                    await on_progress(95 if average else 0, "downloading")
                                    reported = True
                                audio = await self._wait(
                                    client.get("/v1/audio", params={"path": audio_path})
                                )
                                if not audio.is_success:
                                    raise _http_error(audio)
                                try:
                                    audio_bytes, wav = _normalize_wav(audio.content)
                                except (ValueError, struct.error, OverflowError) as exc:
                                    self._discard(req.variants)
                                    raise RuntimeError(
                                        "ACE-Step returned invalid WAV audio"
                                    ) from exc
                                rate, channels = wav.sample_rate, wav.channels
                                duration = wav.frames / rate
                                path.parent.mkdir(parents=True, exist_ok=True)
                                path.write_bytes(audio_bytes)
                                try:
                                    seed = (
                                        int(entry["seed_value"])
                                        if entry.get("seed_value") is not None
                                        else None
                                    )
                                except (TypeError, ValueError):
                                    seed = None
                                metadata = {
                                    key: entry.get(key)
                                    for key in ("seed_value", "metas", "dit_model")
                                }
                                variants.append(
                                    MusicResultVariant(
                                        output_path=str(path),
                                        duration_s=duration,
                                        seed=seed,
                                        metadata=metadata,
                                    )
                                )
                        except Exception:
                            # A non-HTTP failure while downloading take k>0 must not
                            # leave files from earlier takes orphaned on disk.
                            self._discard(req.variants)
                            raise
                        await on_progress(100, "done")
                        if self._cancel.is_set():
                            self._discard(req.variants)
                            raise asyncio.CancelledError
                        primary = variants[0]
                        return MusicResult(
                            output_path=primary.output_path,
                            duration_s=primary.duration_s,
                            sample_rate=rate,
                            channels=channels,
                            seed=primary.seed,
                            metadata=primary.metadata,
                            variants=variants if len(variants) > 1 else [],
                        )
                    if status == 2:
                        detail = item.get("error") or item.get("result") or "unknown error"
                        raise RuntimeError(f"ACE-Step generation failed: {detail}")
                    if status != 0:
                        raise RuntimeError("ACE-Step returned an unknown task status")
                    if _looks_like_missing_task(item, task_id):
                        missing_polls += 1
                        if missing_polls >= _MISSING_TASK_POLL_LIMIT:
                            self._discard(req.variants)
                            raise RuntimeError(
                                f"ACE-Step no longer recognizes task '{task_id}'; "
                                "it may have been evicted after a restart. Stop and retry."
                            )
                    else:
                        missing_polls = 0
                    if self.poll_timeout_s is not None:
                        elapsed = time.monotonic() - started
                        if elapsed >= self.poll_timeout_s:
                            self._discard(req.variants)
                            raise RuntimeError(
                                f"ACE-Step task '{task_id}' exceeded the "
                                f"{self.poll_timeout_s:g} second poll deadline; stop and retry."
                            )
                    estimate = (
                        min(94, int((time.monotonic() - started) / average * 100)) if average else 0
                    )
                    await on_progress(estimate, "running")
                    await self._wait(asyncio.sleep(self.poll_interval))
        except asyncio.CancelledError:
            self._discard(req.variants)
            raise
        except httpx.HTTPError as exc:
            self._discard(req.variants)
            raise RuntimeError(
                f"ACE-Step is unavailable or returned an HTTP error at {self.base_url}: {exc}"
            ) from exc
