"""Vocal synthesis backend protocol and typed request/result schemas (Phase 4 — experimental)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from openmusic.backends.base import ProgressFn

VOCAL_CLONE_CONSENT_STATEMENT = (
    "I confirm I own or have explicit permission to clone this voice, "
    "and I accept the output is an experimental mock preview, not a real clone."
)

VOCAL_CLONE_REAL_CONSENT_STATEMENT = (
    "I confirm I own or have explicit written permission from the vocalist "
    "to synthesize singing with this reference voice, and I accept responsibility "
    "for applicable rights and AI disclosure obligations."
)

SOULX_VOICE_ID = "soulx-reference"
SOULX_SUPPORTED_REFERENCE_LANGUAGES = frozenset({"en", "zh", "yue"})


class VocalNote(BaseModel):
    """Single note in a vocal piano roll sequence."""

    model_config = ConfigDict(extra="forbid")

    start_s: float = Field(ge=0.0)
    duration_s: float = Field(gt=0.0, le=60.0)
    midi_pitch: int = Field(ge=21, le=108)
    lyric: str | None = Field(default=None, max_length=120)


class VocalNoteOverride(BaseModel):
    """Optional per-note expression overrides indexed into VocalRequest.notes."""

    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=0)
    pitch_shift: float | None = Field(default=None, ge=-12.0, le=12.0)
    vibrato: float | None = Field(default=None, ge=0.0, le=1.0)
    vibrato_rate: float | None = Field(default=None, ge=0.5, le=12.0)
    gain: float | None = Field(default=None, ge=0.0, le=2.0)


class VocalRequest(BaseModel):
    """Typed vocal synthesis job request passed to VocalBackend implementations."""

    model_config = ConfigDict(extra="forbid")

    bpm: int = Field(default=120, ge=30, le=300)
    time_signature: str = Field(default="4/4", min_length=3, max_length=16)
    notes: list[VocalNote] = Field(min_length=1, max_length=512)
    voice: str = Field(default="mock-alto", min_length=1, max_length=64)
    reference_asset_id: str | None = None
    reference_audio_path: str | None = None
    reference_transcript: str | None = Field(default=None, max_length=2000)
    reference_language: str = Field(default="en", min_length=2, max_length=16)
    consent_reference_content_sha256: str | None = Field(
        default=None, min_length=64, max_length=64
    )
    vibrato: float = Field(default=0.0, ge=0.0, le=1.0)
    vibrato_rate: float = Field(default=5.5, ge=0.5, le=12.0)
    gain: float = Field(default=1.0, ge=0.0, le=2.0)
    seed: int | None = None
    per_note: list[VocalNoteOverride] | None = None


class VocalResult(BaseModel):
    """Output returned by VocalBackend.synthesize."""

    model_config = ConfigDict(extra="forbid")

    output_path: str
    duration_s: float = Field(gt=0.0)
    sample_rate: int = Field(gt=0)
    channels: int = Field(ge=1, le=2)
    metadata: dict[str, Any] = Field(default_factory=dict)


def asset_content_sha256(path: Path) -> str:
    """Return hex SHA-256 of a reference audio file (full file, streaming)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def is_soulx_voice(voice: str) -> bool:
    """Return True when the client requested the optional SoulX reference voice."""
    return voice.strip() == SOULX_VOICE_ID


def normalize_reference_language(raw: str) -> str:
    """Normalize a SoulX reference language code."""
    lang = raw.strip().casefold()
    if lang in SOULX_SUPPORTED_REFERENCE_LANGUAGES:
        return lang
    raise ValueError(
        f"reference_language must be one of {sorted(SOULX_SUPPORTED_REFERENCE_LANGUAGES)}"
    )


class VocalBackend(Protocol):
    """Protocol for vocal synthesis backends (mock formant preview or future local SVS)."""

    name: str

    async def is_available(self) -> bool:
        """Return whether the vocal backend is ready for local synthesis."""
        ...

    async def synthesize(
        self,
        req: VocalRequest,
        output_path: str,
        on_progress: ProgressFn,
    ) -> VocalResult:
        """Synthesize vocal WAV audio at output_path and report progress."""
        ...

    async def cancel(self) -> None:
        """Cancel an in-flight synthesis task if supported."""
        ...
