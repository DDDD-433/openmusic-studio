"""SoulX-Singer local loopback adapter and consent-gated real vocal core.

Targets the optional user-installed SoulX-Singer loopback service
(``GET /health`` and ``POST /synthesize``). OpenMusic never bundles
SoulX-Singer weights, never ships preset reference voices, never downloads
checkpoints automatically, and never falls back silently to mock audio.
"""

from __future__ import annotations

import array
import asyncio
import hashlib
import ipaddress
import json
import math
import os
import re
import struct
import sys
from collections.abc import Awaitable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit

import httpx
from platformdirs import user_data_dir
from pydantic import BaseModel, ConfigDict, Field

from openmusic.backends.acestep import _normalize_wav, _wav_info, _WavInfo
from openmusic.backends.base import ProgressFn
from openmusic.backends.vocal import VocalNote, VocalNoteOverride, VocalRequest, VocalResult

T = TypeVar("T")

DEFAULT_SOULX_URL = "http://127.0.0.1:8400"
SOULX_URL_ENV = "OPENMUSIC_VOCAL_URL"
SOULX_VOICE_ID = "soulx-reference"
SOULX_MODEL_ID = "soulx-singer-1.0"
SOULX_WEIGHTS_LICENSE = "Apache-2.0"

SOULX_SAMPLE_RATE = 24000
SOULX_HOP_SIZE = 480
SOULX_MIN_MIDI = 21
SOULX_MAX_MIDI = 108
SOULX_MAX_NOTES = 512
SOULX_MAX_TIMELINE_S = 600.0
SOULX_SEGMENT_MAX_S = 28.0
SOULX_SILENCE_THRESHOLD_S = 0.2
SOULX_TAIL_PAD_S = 0.2
SOULX_MIN_FRAME_S = SOULX_HOP_SIZE / SOULX_SAMPLE_RATE

SOULX_MAX_REFERENCE_BYTES = 32 * 1024 * 1024
SOULX_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
SOULX_MIN_REFERENCE_DURATION_S = 1.5
SOULX_MAX_REFERENCE_DURATION_S = 30.0
SOULX_MAX_TRANSCRIPT_CHARS = 2000
SOULX_SUPPORTED_LANGUAGES = ("en", "zh", "yue")

VOCAL_CLONE_REAL_CONSENT_STATEMENT = (
    "I confirm I own or have explicit written permission from the vocalist "
    "to synthesize singing with this reference voice, and I accept responsibility "
    "for applicable rights and AI disclosure obligations."
)

VOCAL_ARTICLE_50_DISCLOSURE = "This audio is machine-generated synthetic singing."

SOULX_INSTALL_HINT = (
    "SoulX-Singer is not installed or its local singing service is not running. "
    "OpenMusic Studio never bundles SoulX-Singer weights, never ships preset "
    "reference voices, and never downloads checkpoints automatically. Install the "
    "Apache-2.0 service via scripts/services/soulx/install.ps1, start it on "
    "http://127.0.0.1:8400 (or set OPENMUSIC_VOCAL_URL), and provide a consented "
    "dry vocal reference with its transcript."
)

SOULX_LOADING_HINT = (
    "SoulX-Singer local service is still loading model weights. Wait until "
    "GET /health reports status 'ok', then retry. OpenMusic Studio never falls "
    "back to mock vocal audio automatically."
)

SOULX_REFERENCE_UNAVAILABLE_HINT = (
    "Real singing synthesis is unavailable without a user-provided, explicitly "
    "consented dry solo vocal reference audio file and matching transcript. "
    "OpenMusic ships no SoulX-Singer preset voices."
)

_MAX_ERROR_DETAIL_CHARS = 500
_HEALTHY_STATES = frozenset({"ok", "ready", "healthy", "up", "running"})
_LOADING_STATES = frozenset(
    {"loading", "starting", "warming", "warming_up", "initializing", "queued"}
)
_SUPPORTED_LANGUAGE_ALIASES: dict[str, Literal["English", "Mandarin", "Cantonese"]] = {
    "en": "English",
    "en-us": "English",
    "en-gb": "English",
    "english": "English",
    "zh": "Mandarin",
    "zh-cn": "Mandarin",
    "mandarin": "Mandarin",
    "yue": "Cantonese",
    "zh-hk": "Cantonese",
    "cantonese": "Cantonese",
}
_EN_WORD_RE = re.compile(r"^[A-Za-z]+(?:'[A-Za-z]+)*$")
_ZH_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_PUNCT_STRIP_RE = re.compile(r"""[?.,!;:"'()\[\]{}]+""")


class SoulxError(RuntimeError):
    """Base error for SoulX-Singer adapter failures."""


class SoulxOriginError(SoulxError):
    """Raised when a URL or browser request violates loopback/same-origin bounds."""


class SoulxConsentError(SoulxError):
    """Raised when strict non-mock vocal cloning consent is missing or mismatched."""


class SoulxReferenceUnavailableError(SoulxError):
    """Raised when the required dry vocal reference or transcript is missing."""


class SoulxServiceUnavailableError(SoulxError):
    """Raised when the local SoulX loopback service is unreachable or not ready."""


class SoulxValidationError(ValueError):
    """Raised when request inputs, file bounds, paths, or WAV payloads are invalid."""


class SoulxConsent(BaseModel):
    """Explicit consent attestation required for real singing synthesis."""

    model_config = ConfigDict(extra="forbid")

    confirmed: bool = False
    statement: str = ""
    recorded_at: datetime | None = None


class SoulxScoreSegment(BaseModel):
    """Single bounded score segment sent to the external SoulX service."""

    model_config = ConfigDict(extra="forbid")

    index: str
    language: Literal["English", "Mandarin", "Cantonese"]
    time_ms: tuple[int, int]
    durations_s: list[float]
    texts: list[str]
    note_pitches: list[int]
    note_types: list[int]


class SoulxHealth(BaseModel):
    """Honest SoulX-Singer service and reference-readiness status."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "loading", "error", "unavailable"] = "unavailable"
    ready: bool = False
    busy: bool = False
    voices: list[Any] = Field(default_factory=list)
    requires_reference: bool = True
    requires_transcript: bool = True
    supported_languages: list[str] = Field(default_factory=lambda: ["en", "zh", "yue"])
    detail: str | None = None
    model: str | None = None
    device: str | None = None


def soulx_url() -> str:
    """Return the validated loopback origin for the local SoulX service."""
    return _soulx_origin(os.environ.get(SOULX_URL_ENV, DEFAULT_SOULX_URL))


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.strip().casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip()).is_loopback
    except ValueError:
        return False


def _soulx_origin(value: str) -> str:
    parsed = urlsplit(value)
    host = parsed.hostname
    allowed_host = _is_loopback_host(host)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid SoulX vocal service port") from exc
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
        raise ValueError(f"{SOULX_URL_ENV} must be a local loopback HTTP(S) origin")
    return value.rstrip("/")


def _split_host_header(host_header: str) -> tuple[str, int | None]:
    value = host_header.strip()
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return value, None
        name = value[1:end]
        rest = value[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return name, int(rest[1:])
        return name, None
    if value.count(":") == 1:
        name, _, port_text = value.partition(":")
        if port_text.isdigit():
            return name, int(port_text)
    return value, None


def _default_port(scheme: str) -> int:
    return 443 if scheme.casefold() == "https" else 80


def assert_same_origin_headers(
    origin: str | None,
    host: str | None,
    *,
    scheme: str = "http",
) -> None:
    """Enforce OpenMusic's same-origin + loopback Host contract for mutations."""
    if host is not None:
        host_name, _ = _split_host_header(host)
        if not _is_loopback_host(host_name):
            raise SoulxOriginError("Non-loopback Host headers are not allowed")
    if not origin:
        return
    if not host:
        raise SoulxOriginError("Cross-origin requests are not allowed")
    host_name, host_port = _split_host_header(host)
    if not _is_loopback_host(host_name):
        raise SoulxOriginError("Cross-origin requests are not allowed")
    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise SoulxOriginError("Cross-origin requests are not allowed")
    if not _is_loopback_host(parsed.hostname):
        raise SoulxOriginError("Cross-origin requests are not allowed")
    req_scheme = scheme.casefold()
    origin_port = parsed.port if parsed.port is not None else _default_port(parsed.scheme)
    effective_host_port = host_port if host_port is not None else _default_port(req_scheme)
    if (
        parsed.scheme.casefold() != req_scheme
        or parsed.hostname.casefold() != host_name.casefold()
        or origin_port != effective_host_port
    ):
        raise SoulxOriginError("Cross-origin requests are not allowed")


def default_data_dir() -> Path:
    """Resolve OpenMusic's configured data directory."""
    raw = os.environ.get("OPENMUSIC_DATA_DIR")
    return Path(raw if raw else user_data_dir("OpenMusicStudio")).resolve()


def validate_path_within_root(
    path: str | Path,
    *,
    allowed_root: Path | None = None,
    label: str = "path",
) -> Path:
    """Ensure a filesystem path resolves strictly inside the allowed root directory."""
    if not str(path).strip():
        raise SoulxValidationError(f"{label} must not be empty")
    root = (allowed_root or default_data_dir()).resolve()
    candidate = Path(path).resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise SoulxValidationError(
            f"{label} must resolve inside the allowed data directory ({root})"
        )
    return candidate


def coerce_consent(consent: SoulxConsent | dict[str, Any] | None) -> SoulxConsent | None:
    """Normalize a consent dict or model without mutating statement text."""
    if consent is None:
        return None
    if isinstance(consent, SoulxConsent):
        return consent
    if isinstance(consent, dict):
        return SoulxConsent.model_validate(consent)
    raise SoulxConsentError("Invalid consent payload")


def validate_soulx_consent(consent: SoulxConsent | dict[str, Any] | None) -> SoulxConsent:
    """Require strict non-mock consent matching VOCAL_CLONE_REAL_CONSENT_STATEMENT."""
    parsed = coerce_consent(consent)
    if parsed is None or parsed.confirmed is not True:
        raise SoulxConsentError(
            "Real singing synthesis requires explicit confirmed consent: "
            f"{VOCAL_CLONE_REAL_CONSENT_STATEMENT}"
        )
    if parsed.statement != VOCAL_CLONE_REAL_CONSENT_STATEMENT:
        raise SoulxConsentError(
            "Consent statement mismatch (mock preview consent is not valid for real "
            f"SoulX synthesis). Exact required statement: {VOCAL_CLONE_REAL_CONSENT_STATEMENT}"
        )
    return SoulxConsent(
        confirmed=True,
        statement=parsed.statement,
        recorded_at=parsed.recorded_at or datetime.now(UTC),
    )


def normalize_language(language: str | None) -> Literal["English", "Mandarin", "Cantonese"]:
    """Map supported language aliases or raise SoulxValidationError."""
    raw = (language or "en").strip().casefold()
    mapped = _SUPPORTED_LANGUAGE_ALIASES.get(raw)
    if mapped is None:
        raise SoulxValidationError(
            f"Unsupported SoulX-Singer language '{language}'; supported: en, zh, yue"
        )
    return mapped


def _has_supported_transcript_tokens(transcript: str) -> bool:
    for raw in transcript.split():
        cleaned = _PUNCT_STRIP_RE.sub("", raw)
        if not cleaned or cleaned in {"<SP>", "<AP>", "-", "~"}:
            continue
        if _EN_WORD_RE.fullmatch(cleaned) or _ZH_CHAR_RE.search(cleaned):
            return True
    return False


def validate_reference_transcript(transcript: str | None) -> str:
    """Validate required non-empty dry-reference transcript."""
    if transcript is None or not transcript.strip():
        raise SoulxReferenceUnavailableError(
            "Reference vocal transcript is required for SoulX-Singer synthesis."
        )
    cleaned = " ".join(transcript.strip().split())
    if len(cleaned) > SOULX_MAX_TRANSCRIPT_CHARS:
        raise SoulxValidationError(
            f"Reference transcript exceeds {SOULX_MAX_TRANSCRIPT_CHARS} characters"
        )
    if not _has_supported_transcript_tokens(cleaned):
        raise SoulxValidationError(
            "Reference transcript must contain English, Mandarin, or Cantonese words."
        )
    return cleaned


def validate_reference_audio(
    reference_audio_path: str | Path | None,
    *,
    allowed_root: Path | None = None,
    max_bytes: int = SOULX_MAX_REFERENCE_BYTES,
) -> tuple[Path, bytes, _WavInfo]:
    """Validate existence, bounds, and WAV structure of the dry vocal reference."""
    if reference_audio_path is None or not str(reference_audio_path).strip():
        raise SoulxReferenceUnavailableError(SOULX_REFERENCE_UNAVAILABLE_HINT)
    resolved = validate_path_within_root(
        reference_audio_path,
        allowed_root=allowed_root,
        label="reference_audio_path",
    )
    if not resolved.is_file():
        raise SoulxReferenceUnavailableError(
            f"Dry reference vocal file is unavailable at {resolved}"
        )
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise SoulxReferenceUnavailableError(
            f"Dry reference vocal file cannot be accessed: {exc}"
        ) from exc
    if size <= 0:
        raise SoulxReferenceUnavailableError("Dry reference vocal file is empty")
    if size > max_bytes:
        raise SoulxValidationError(
            f"Dry reference vocal file exceeds {max_bytes // (1024 * 1024)} MiB limit"
        )
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        raise SoulxReferenceUnavailableError(
            f"Dry reference vocal file could not be read: {exc}"
        ) from exc
    if len(raw) > max_bytes:
        raise SoulxValidationError(
            f"Dry reference vocal file exceeds {max_bytes // (1024 * 1024)} MiB limit"
        )
    try:
        wav_bytes, info = _normalize_wav(raw)
    except (ValueError, struct.error, OverflowError) as exc:
        raise SoulxValidationError(
            f"Dry reference vocal file must be a valid PCM/float32 WAV: {exc}"
        ) from exc
    duration_s = info.frames / info.sample_rate
    if duration_s < SOULX_MIN_REFERENCE_DURATION_S:
        raise SoulxValidationError(
            f"Dry reference vocal is too short ({duration_s:.2f}s; minimum "
            f"{SOULX_MIN_REFERENCE_DURATION_S:.1f}s)"
        )
    if duration_s > SOULX_MAX_REFERENCE_DURATION_S:
        raise SoulxValidationError(
            f"Dry reference vocal is too long ({duration_s:.2f}s; maximum "
            f"{SOULX_MAX_REFERENCE_DURATION_S:.1f}s)"
        )
    return resolved, wav_bytes, info


def _clean_note_lyric(raw: str | None) -> str:
    if raw is None:
        return "la"
    stripped = raw.strip()
    if not stripped:
        return "la"
    if stripped in {"<SP>", "<AP>"}:
        return "<SP>"
    if stripped in {"-", "~"}:
        return "-"
    cleaned = _PUNCT_STRIP_RE.sub("", stripped)
    return cleaned if cleaned else "<SP>"


def _override_map(req: VocalRequest) -> dict[int, VocalNoteOverride]:
    mapping: dict[int, VocalNoteOverride] = {}
    note_count = len(req.notes)
    for override in req.per_note or []:
        if override.index < 0 or override.index >= note_count:
            raise SoulxValidationError(
                f"per_note index {override.index} is outside the notes array"
            )
        mapping[override.index] = override
    return mapping


def _validate_notes_timeline(notes: list[VocalNote]) -> None:
    if not notes:
        raise SoulxValidationError("notes must not be empty")
    if len(notes) > SOULX_MAX_NOTES:
        raise SoulxValidationError(f"notes cannot exceed {SOULX_MAX_NOTES} entries")
    for prev, cur in zip(notes, notes[1:], strict=False):
        if cur.start_s < prev.start_s:
            raise SoulxValidationError("notes must be sorted by start_s")
        if prev.start_s + prev.duration_s > cur.start_s + 1e-6:
            raise SoulxValidationError("notes must not overlap")
    total_end = max(note.start_s + note.duration_s for note in notes)
    if total_end > SOULX_MAX_TIMELINE_S:
        raise SoulxValidationError(
            f"Total vocal timeline ({total_end:.2f}s) exceeds {SOULX_MAX_TIMELINE_S:.0f}s limit"
        )


def _append_timeline_item(
    items: list[tuple[float, str, int, int]],
    *,
    duration_s: float,
    text: str,
    pitch: int,
    note_type: int,
) -> None:
    if duration_s <= 0.0:
        return
    if items and text == "<SP>" and items[-1][1] == "<SP>":
        prev_dur, prev_txt, prev_pitch, prev_type = items[-1]
        items[-1] = (prev_dur + duration_s, prev_txt, prev_pitch, prev_type)
    else:
        items.append((duration_s, text, pitch, note_type))


def build_soulx_score_segments(
    req: VocalRequest,
    *,
    language: str = "en",
) -> tuple[list[SoulxScoreSegment], dict[str, Any]]:
    """Map VocalRequest notes/overrides into bounded SoulX-Singer score segments."""
    if req.voice.strip().casefold().startswith("mock-"):
        raise SoulxValidationError(
            f"Mock voice preset '{req.voice}' is not supported by SoulxVocalBackend; "
            f"use '{SOULX_VOICE_ID}' with a consented dry reference and transcript."
        )
    if req.voice.strip() not in {SOULX_VOICE_ID, "user-reference", "custom"}:
        raise SoulxValidationError(
            f"Unknown SoulX voice '{req.voice}'; OpenMusic ships no preset voices, "
            f"use '{SOULX_VOICE_ID}'."
        )
    _validate_notes_timeline(req.notes)
    overrides = _override_map(req)
    mapped_language = normalize_language(language)

    items: list[tuple[float, str, int, int]] = []
    cursor_s = 0.0
    last_singing_text: str | None = None
    rounded_pitch_shifts = 0
    vibrato_ignored = req.vibrato > 0.0

    for idx, note in enumerate(req.notes):
        override = overrides.get(idx)
        if override is not None and (
            (override.vibrato is not None and override.vibrato > 0.0)
            or override.vibrato_rate is not None
        ):
            vibrato_ignored = True

        gap = note.start_s - cursor_s
        if idx == 0:
            if gap >= SOULX_MIN_FRAME_S:
                _append_timeline_item(
                    items,
                    duration_s=gap,
                    text="<SP>",
                    pitch=0,
                    note_type=1,
                )
        elif gap > SOULX_SILENCE_THRESHOLD_S:
            _append_timeline_item(
                items,
                duration_s=gap,
                text="<SP>",
                pitch=0,
                note_type=1,
            )
        elif gap > 0.0 and items:
            prev_dur, prev_txt, prev_pitch, prev_type = items[-1]
            items[-1] = (prev_dur + gap, prev_txt, prev_pitch, prev_type)

        raw_shift = override.pitch_shift if override and override.pitch_shift else 0.0
        semitone_shift = int(round(raw_shift))
        if abs(raw_shift - semitone_shift) > 1e-6:
            rounded_pitch_shifts += 1
        effective_pitch = max(
            SOULX_MIN_MIDI, min(SOULX_MAX_MIDI, note.midi_pitch + semitone_shift)
        )

        token = _clean_note_lyric(note.lyric)
        if token == "<SP>":
            _append_timeline_item(
                items,
                duration_s=note.duration_s,
                text="<SP>",
                pitch=0,
                note_type=1,
            )
        elif token == "-":
            if last_singing_text is not None:
                _append_timeline_item(
                    items,
                    duration_s=note.duration_s,
                    text=last_singing_text,
                    pitch=effective_pitch,
                    note_type=3,
                )
            else:
                last_singing_text = "la"
                _append_timeline_item(
                    items,
                    duration_s=note.duration_s,
                    text="la",
                    pitch=effective_pitch,
                    note_type=2,
                )
        else:
            last_singing_text = token
            _append_timeline_item(
                items,
                duration_s=note.duration_s,
                text=token,
                pitch=effective_pitch,
                note_type=2,
            )
        cursor_s = note.start_s + note.duration_s

    _append_timeline_item(
        items,
        duration_s=SOULX_TAIL_PAD_S,
        text="<SP>",
        pitch=0,
        note_type=1,
    )

    segments: list[SoulxScoreSegment] = []
    cur_durs: list[float] = []
    cur_texts: list[str] = []
    cur_pitches: list[int] = []
    cur_types: list[int] = []
    seg_start_s = 0.0
    seg_dur_s = 0.0

    def flush() -> None:
        nonlocal seg_start_s, seg_dur_s
        if not cur_texts:
            return
        start_ms = int(round(seg_start_s * 1000.0))
        end_ms = int(round((seg_start_s + seg_dur_s) * 1000.0))
        segments.append(
            SoulxScoreSegment(
                index=f"target_{len(segments)}",
                language=mapped_language,
                time_ms=(start_ms, end_ms),
                durations_s=[round(d, 4) for d in cur_durs],
                texts=list(cur_texts),
                note_pitches=list(cur_pitches),
                note_types=list(cur_types),
            )
        )
        cur_durs.clear()
        cur_texts.clear()
        cur_pitches.clear()
        cur_types.clear()
        seg_start_s += seg_dur_s
        seg_dur_s = 0.0

    for dur, txt, pitch, ntype in items:
        if cur_texts and seg_dur_s + dur > SOULX_SEGMENT_MAX_S:
            # Skip trailing long silence at segment boundary to avoid dead segments.
            if txt == "<SP>" and len(cur_texts) > 0:
                cur_durs.append(dur)
                cur_texts.append(txt)
                cur_pitches.append(pitch)
                cur_types.append(ntype)
                seg_dur_s += dur
                flush()
                continue
            flush()
        if not cur_texts and txt == "<SP>" and len(segments) > 0 and dur > 1.0:
            # Pure inter-segment silence advances absolute start_ms without wasting compute.
            seg_start_s += dur
            continue
        cur_durs.append(dur)
        cur_texts.append(txt)
        cur_pitches.append(pitch)
        cur_types.append(ntype)
        seg_dur_s += dur

    flush()
    if not segments:
        raise SoulxValidationError("Score contains no synthesizable segments")

    info = {
        "language": mapped_language,
        "segments_count": len(segments),
        "vibrato_ignored": vibrato_ignored,
        "pitch_shifts_rounded": rounded_pitch_shifts,
    }
    return segments, info


def _has_gain_adjustments(req: VocalRequest) -> bool:
    if abs(req.gain - 1.0) > 1e-6:
        return True
    return any(o.gain is not None and abs(o.gain - 1.0) > 1e-6 for o in (req.per_note or []))


def apply_note_gain_envelope(wav_bytes: bytes, req: VocalRequest) -> bytes:
    """Apply global + per-note gain envelopes to 16-bit PCM WAV bytes smoothly."""
    normalized, info = _normalize_wav(wav_bytes)
    if not _has_gain_adjustments(req):
        return normalized
    if info.channels != 1:
        raise SoulxValidationError("Expected mono WAV output for gain post-processing")
    norm_info = _wav_info(normalized)
    if norm_info.data_size != norm_info.frames * 2:
        raise SoulxValidationError("Expected 16-bit PCM WAV output for gain post-processing")

    pcm = array.array("h")
    pcm.frombytes(
        normalized[norm_info.data_offset : norm_info.data_offset + norm_info.data_size]
    )
    if sys.byteorder != "little":
        pcm.byteswap()

    overrides = _override_map(req)
    total = len(pcm)
    sr = info.sample_rate
    gains = [float(req.gain)] * total
    ramp_samples = max(1, int(round(0.010 * sr)))

    for idx, note in enumerate(req.notes):
        override = overrides.get(idx)
        if override is None or override.gain is None:
            continue
        start_idx = max(0, int(round(note.start_s * sr)))
        end_idx = min(total, int(round((note.start_s + note.duration_s) * sr)))
        if end_idx <= start_idx:
            continue
        target_gain = float(req.gain) * float(override.gain)
        span = end_idx - start_idx
        fade = min(ramp_samples, max(1, span // 4))
        for pos in range(start_idx, end_idx):
            local_in = pos - start_idx
            local_out = end_idx - 1 - pos
            weight = 1.0
            if local_in < fade:
                weight = min(weight, (local_in + 1) / fade)
            if local_out < fade:
                weight = min(weight, (local_out + 1) / fade)
            gains[pos] = gains[pos] * (1.0 - weight) + target_gain * weight

    out = array.array("h")
    for sample, gain in zip(pcm, gains, strict=True):
        scaled = (sample / 32768.0) * gain
        if abs(scaled) > 0.98:
            scaled = math.tanh(scaled)
        int_val = int(round(max(-1.0, min(1.0, scaled)) * 32767.0))
        out.append(max(-32768, min(32767, int_val)))

    if sys.byteorder != "little":
        out.byteswap()
    payload = out.tobytes()
    header = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16)
    body = header + b"data" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WAVE" + body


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


def _health_state(
    body: dict[str, Any],
) -> tuple[Literal["ok", "loading", "error"], str | None]:
    status = body.get("status") or body.get("state")
    if isinstance(status, str) and status.strip():
        normalized = status.strip().casefold()
        if normalized in _HEALTHY_STATES:
            return "ok", None
        if normalized in _LOADING_STATES:
            return "loading", f"SoulX-Singer service is {status.strip()}."
        detail = body.get("error") or body.get("message") or body.get("detail")
        if isinstance(detail, dict):
            detail = detail.get("message")
        return "error", (
            str(detail) if detail else f"SoulX-Singer reported status '{status.strip()}'."
        )
    if body.get("ok") is True or body.get("loaded") is True:
        return "ok", None
    if body.get("ok") is False:
        return "error", "SoulX-Singer service reported ok=false."
    return "error", "SoulX-Singer health response has no status."


def _header_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("X-Audio-Seconds")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value <= 0.0:
        return None
    return value


def _effective_seed(req: VocalRequest, transcript: str, ref_bytes: bytes) -> int:
    if req.seed is not None:
        return int(req.seed)
    digest = hashlib.sha256()
    digest.update(transcript.encode("utf-8"))
    digest.update(ref_bytes[:65536])
    digest.update(req.model_dump_json().encode("utf-8"))
    return int.from_bytes(digest.digest()[:4], "big")


class SoulxVocalBackend:
    """Optional local loopback adapter for SoulX-Singer score-conditioned singing."""

    name = "soulx"

    def __init__(
        self,
        base_url: str | None = None,
        *,
        reference_audio_path: str | Path | None = None,
        reference_transcript: str | None = None,
        reference_language: str = "en",
        consent: SoulxConsent | dict[str, Any] | None = None,
        allowed_root: Path | None = None,
        request_origin: str | None = None,
        request_host: str | None = None,
        request_scheme: str = "http",
        n_steps: int = 32,
        cfg: float = 3.0,
        auto_shift: bool = False,
        pitch_shift: int = 0,
        transport: httpx.AsyncBaseTransport | None = None,
        request_timeout_s: float = 600.0,
        health_timeout_s: float = 3.0,
    ) -> None:
        self.base_url = _soulx_origin(base_url if base_url is not None else soulx_url())
        self.reference_audio_path = reference_audio_path
        self.reference_transcript = reference_transcript
        self.reference_language = reference_language
        self.consent = consent
        self.allowed_root = allowed_root
        self.request_origin = request_origin
        self.request_host = request_host
        self.request_scheme = request_scheme
        self.n_steps = n_steps
        self.cfg = cfg
        self.auto_shift = auto_shift
        self.pitch_shift = pitch_shift
        self.transport = transport
        self.request_timeout_s = request_timeout_s
        self.health_timeout_s = health_timeout_s
        self._cancelled = False
        self._cancel_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    async def cancel(self) -> None:
        self._cancelled = True
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        for loop, event in list(self._cancel_waiters):
            if loop.is_closed():
                continue
            if loop is running_loop:
                event.set()
            else:
                loop.call_soon_threadsafe(event.set)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            transport=self.transport,
            timeout=self.request_timeout_s,
            follow_redirects=False,
            trust_env=False,
        )

    async def _wait(self, awaitable: Awaitable[T]) -> T:
        if self._cancelled:
            if hasattr(awaitable, "close"):
                awaitable.close()
            raise asyncio.CancelledError
        loop = asyncio.get_running_loop()
        cancel_event = asyncio.Event()
        waiter = (loop, cancel_event)
        self._cancel_waiters.append(waiter)
        if self._cancelled:
            cancel_event.set()
        task = asyncio.ensure_future(awaitable)
        cancelled = asyncio.create_task(cancel_event.wait())
        try:
            done, _ = await asyncio.wait(
                {task, cancelled}, return_when=asyncio.FIRST_COMPLETED
            )
            if cancelled in done:
                exc = cancelled.exception()
                if exc is not None:
                    raise exc
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise asyncio.CancelledError
            return task.result()
        finally:
            try:
                self._cancel_waiters.remove(waiter)
            except ValueError:
                pass
            cancelled.cancel()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, cancelled, return_exceptions=True)

    async def service_health(self) -> SoulxHealth:
        """Probe the external SoulX loopback service without claiming preset voices."""
        try:
            async with self._client() as client:
                response = await client.get("/health", timeout=self.health_timeout_s)
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            return SoulxHealth(
                status="unavailable",
                ready=False,
                detail=f"SoulX-Singer service is unreachable at {self.base_url}: {exc}",
            )
        try:
            body = response.json()
        except ValueError:
            if not response.is_success:
                return SoulxHealth(
                    status="error",
                    ready=False,
                    detail=(
                        f"SoulX-Singer service returned HTTP {response.status_code}: "
                        f"{_error_detail(response)}"
                    ),
                )
            return SoulxHealth(
                status="error",
                ready=False,
                detail="SoulX-Singer service returned an invalid JSON health response.",
            )
        if not isinstance(body, dict):
            return SoulxHealth(
                status="error",
                ready=False,
                detail="SoulX-Singer service returned an invalid health response.",
            )
        status, detail = _health_state(body)
        if not response.is_success and status != "loading":
            return SoulxHealth(
                status="error",
                ready=False,
                detail=(
                    f"SoulX-Singer service returned HTTP {response.status_code}: "
                    f"{detail or _error_detail(response)}"
                ),
            )
        langs = body.get("supported_languages")
        supported = (
            [str(x) for x in langs]
            if isinstance(langs, list) and langs
            else list(SOULX_SUPPORTED_LANGUAGES)
        )
        return SoulxHealth(
            status=status,
            ready=status == "ok",
            busy=body.get("busy") is True,
            voices=[],  # Never expose shipped or upstream example voices
            requires_reference=True,
            requires_transcript=True,
            supported_languages=supported,
            detail=detail,
            model=str(body["backend"]) if body.get("backend") else None,
            device=str(body["device"]) if body.get("device") else None,
        )

    async def health(
        self,
        *,
        reference_audio_path: str | Path | None = None,
        reference_transcript: str | None = None,
        consent: SoulxConsent | dict[str, Any] | None = None,
        allowed_root: Path | None = None,
    ) -> SoulxHealth:
        """Check daemon health plus reference/transcript/consent availability."""
        svc = await self.service_health()
        if svc.status != "ok":
            return svc
        ref_path = (
            reference_audio_path
            if reference_audio_path is not None
            else self.reference_audio_path
        )
        transcript = (
            reference_transcript
            if reference_transcript is not None
            else self.reference_transcript
        )
        effective_consent = consent if consent is not None else self.consent
        root = allowed_root if allowed_root is not None else self.allowed_root
        try:
            validate_reference_audio(ref_path, allowed_root=root)
            validate_reference_transcript(transcript)
            validate_soulx_consent(effective_consent)
        except (SoulxReferenceUnavailableError, SoulxConsentError, SoulxValidationError) as exc:
            return SoulxHealth(
                status="unavailable",
                ready=False,
                busy=svc.busy,
                voices=[],
                requires_reference=True,
                requires_transcript=True,
                supported_languages=svc.supported_languages,
                detail=str(exc),
                model=svc.model,
                device=svc.device,
            )
        return svc

    async def is_available(self) -> bool:
        """Return True only when service is ok AND consented dry reference is present."""
        return (await self.health()).status == "ok"

    async def synthesize(
        self,
        req: VocalRequest,
        output_path: str,
        on_progress: ProgressFn,
    ) -> VocalResult:
        """Synthesize real singing using instance-bound consent and transcript."""
        return await self.synthesize_with_options(
            req,
            output_path,
            on_progress,
        )

    async def synthesize_with_options(
        self,
        req: VocalRequest,
        output_path: str,
        on_progress: ProgressFn,
        *,
        reference_transcript: str | None = None,
        reference_language: str | None = None,
        consent: SoulxConsent | dict[str, Any] | None = None,
        allowed_root: Path | None = None,
        request_origin: str | None = None,
        request_host: str | None = None,
        request_scheme: str | None = None,
    ) -> VocalResult:
        """Validate same-origin, consent, dry reference, and synthesize via loopback."""
        if self._cancelled:
            raise asyncio.CancelledError

        origin = request_origin if request_origin is not None else self.request_origin
        host = request_host if request_host is not None else self.request_host
        scheme = request_scheme if request_scheme is not None else self.request_scheme
        assert_same_origin_headers(origin, host, scheme=scheme)

        verified_consent = validate_soulx_consent(
            consent if consent is not None else self.consent
        )

        root = allowed_root if allowed_root is not None else self.allowed_root
        out_path = validate_path_within_root(
            output_path, allowed_root=root, label="output_path"
        )
        ref_candidate = req.reference_audio_path or self.reference_audio_path
        ref_path, ref_wav_bytes, ref_info = validate_reference_audio(
            ref_candidate, allowed_root=root
        )
        transcript = validate_reference_transcript(
            reference_transcript
            if reference_transcript is not None
            else self.reference_transcript
        )
        lang_raw = (
            reference_language
            if reference_language is not None
            else self.reference_language
        )
        segments, score_info = build_soulx_score_segments(req, language=lang_raw)
        seed = _effective_seed(req, transcript, ref_wav_bytes)

        payload = {
            "control": "score",
            "reference_transcript": transcript,
            "reference_language": score_info["language"],
            "seed": seed,
            "n_steps": self.n_steps,
            "cfg": self.cfg,
            "auto_shift": self.auto_shift,
            "pitch_shift": self.pitch_shift,
            "segments": [seg.model_dump() for seg in segments],
        }

        await on_progress(0, "connecting")
        temp_path = out_path.with_name(f"{out_path.name}.part")
        try:
            async with self._client() as client:
                await on_progress(5, "synthesizing")
                try:
                    response = await self._wait(
                        client.post(
                            "/synthesize",
                            data={"payload": json.dumps(payload, ensure_ascii=False)},
                            files={
                                "reference_audio": (
                                    ref_path.name,
                                    ref_wav_bytes,
                                    "audio/wav",
                                )
                            },
                        )
                    )
                except httpx.HTTPError as exc:
                    raise SoulxServiceUnavailableError(
                        "SoulX-Singer local service is unavailable or returned an HTTP "
                        f"error at {self.base_url}: {exc}"
                    ) from exc

            if self._cancelled:
                raise asyncio.CancelledError

            if response.status_code == 503:
                raise SoulxServiceUnavailableError(
                    f"SoulX-Singer service is loading or busy at {self.base_url}: "
                    f"{_error_detail(response)}"
                )
            if not response.is_success:
                raise SoulxError(
                    f"SoulX-Singer rejected the request (HTTP {response.status_code}): "
                    f"{_error_detail(response)}"
                )
            if len(response.content) > SOULX_MAX_RESPONSE_BYTES:
                raise SoulxValidationError(
                    "SoulX-Singer response WAV exceeds maximum allowed size"
                )

            try:
                wav_bytes = apply_note_gain_envelope(response.content, req)
                _, wav_info = _normalize_wav(wav_bytes)
            except (ValueError, struct.error, OverflowError) as exc:
                raise SoulxError(
                    f"SoulX-Singer returned invalid WAV audio: {exc}"
                ) from exc
            if wav_info.frames <= 0:
                raise SoulxError("SoulX-Singer returned empty WAV audio")

            out_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path.write_bytes(wav_bytes)
            if self._cancelled:
                raise asyncio.CancelledError
            temp_path.replace(out_path)

            await on_progress(95, "writing")
            await on_progress(100, "done")

            reported = _header_seconds(response)
            duration_s = (
                reported
                if reported is not None
                else wav_info.frames / wav_info.sample_rate
            )
            recorded_at = (
                verified_consent.recorded_at.isoformat()
                if verified_consent.recorded_at
                else datetime.now(UTC).isoformat()
            )
            return VocalResult(
                output_path=str(out_path),
                duration_s=duration_s,
                sample_rate=wav_info.sample_rate,
                channels=wav_info.channels,
                metadata={
                    "service": "soulx-loopback",
                    "model_id": SOULX_MODEL_ID,
                    "weights_license": SOULX_WEIGHTS_LICENSE,
                    "training_provenance_disclosed": False,
                    "article_50_disclosure": VOCAL_ARTICLE_50_DISCLOSURE,
                    "experimental": True,
                    "mock_vocal": False,
                    "mock": False,
                    "cloned_voice": True,
                    "voice": req.voice,
                    "reference_asset_id": req.reference_asset_id,
                    "reference_duration_s": round(ref_info.frames / ref_info.sample_rate, 3),
                    "reference_transcript": transcript,
                    "consent_statement": verified_consent.statement,
                    "consent_recorded_at": recorded_at,
                    "language": score_info["language"],
                    "seed": seed,
                    "n_steps": self.n_steps,
                    "cfg": self.cfg,
                    "auto_shift": self.auto_shift,
                    "segments_count": score_info["segments_count"],
                    "vibrato_ignored": score_info["vibrato_ignored"],
                    "pitch_shifts_rounded": score_info["pitch_shifts_rounded"],
                    "duration_source": "x-audio-seconds" if reported is not None else "wav-header",
                },
            )
        except BaseException:
            out_path.unlink(missing_ok=True)
            temp_path.unlink(missing_ok=True)
            raise
