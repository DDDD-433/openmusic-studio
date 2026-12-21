"""TTS narration backend protocol and the deterministic mock renderer (Phase 6).

The mock renderer is an explicit preview: it synthesizes deterministic
speech-shaped placeholder audio (syllable envelopes over formant tones), never
claims to be Kokoro or any other neural TTS model, and marks every result with
``mock_speech`` metadata so jobs, assets, and exports can say so honestly.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import random
import re
import struct
import wave
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from openmusic.backends.base import ProgressFn

RATE = 24000
CHANNELS = 1
SAMPLE_WIDTH = 2
MIN_SPEED = 0.5
MAX_SPEED = 2.0
MAX_TEXT_CHARS = 10000
MAX_TTS_DURATION_S = 600.0
MIN_TTS_DURATION_S = 0.35
_BLOCK_SAMPLES = 4096
_TAU = 2.0 * math.pi

SPEECH_ARTICLE_50_DISCLOSURE = "This audio is machine-generated synthetic speech."

#: The exact consent statement is the Phase 4 §17 statement, imported by the
#: API layer from ``openmusic.backends.vocal`` rather than redefined here.
MOCK_CLONE_PREVIEW_VOICE = "mock-clone-preview"

MOCK_TTS_VOICES: tuple[dict[str, Any], ...] = (
    {
        "id": "mock-narrator",
        "name": "Mock Narrator (Experimental)",
        "kind": "preset",
        "language": "en",
        "experimental": True,
        "available": True,
        "description": (
            "Deterministic mock speech-shaped placeholder synthesis; not a neural "
            "TTS voice and not Kokoro output."
        ),
    },
    {
        "id": "mock-warm",
        "name": "Mock Warm (Experimental)",
        "kind": "preset",
        "language": "en",
        "experimental": True,
        "available": True,
        "description": (
            "Lower-pitched deterministic placeholder voice for mock narration previews."
        ),
    },
    {
        "id": "mock-bright",
        "name": "Mock Bright (Experimental)",
        "kind": "preset",
        "language": "en",
        "experimental": True,
        "available": True,
        "description": (
            "Higher-pitched deterministic placeholder voice for mock narration previews."
        ),
    },
    {
        "id": "mock-deep",
        "name": "Mock Deep (Experimental)",
        "kind": "preset",
        "language": "en",
        "experimental": True,
        "available": True,
        "description": (
            "Deep deterministic mock placeholder voice; synthesized locally, not a real model."
        ),
    },
    {
        "id": MOCK_CLONE_PREVIEW_VOICE,
        "name": "Mock Clone Preview (Experimental)",
        "kind": "preset",
        "language": "en",
        "experimental": True,
        "available": True,
        "description": (
            "Reference-seeded deterministic mock preview for the consent-gated "
            "clone experiment; never a real voice clone."
        ),
    },
)

MOCK_TTS_VOICE_IDS = frozenset(str(voice["id"]) for voice in MOCK_TTS_VOICES)

# fundamental Hz and the first three formants for each mock voice character.
_VOICE_PROFILES: dict[str, tuple[float, tuple[float, float, float]]] = {
    "mock-narrator": (120.0, (700.0, 1220.0, 2600.0)),
    "mock-warm": (101.0, (520.0, 920.0, 2400.0)),
    "mock-bright": (188.0, (850.0, 1600.0, 2900.0)),
    "mock-deep": (86.0, (430.0, 820.0, 2200.0)),
}
_VOWEL_GROUPS = re.compile(r"[aeiouyAEIOUY]+")


class TtsRequest(BaseModel):
    """Typed TTS job request handed to TtsBackend implementations."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    voice: str = Field(min_length=1, max_length=64)
    speed: float = Field(default=1.0, ge=MIN_SPEED, le=MAX_SPEED)
    # Internal fields used only by the consent-gated mock clone preview.
    reference_asset_id: str | None = None
    reference_seed: int | None = None
    mock_clone_preview: bool = False


class TtsResult(BaseModel):
    output_path: str
    duration_s: float
    sample_rate: int
    channels: int
    metadata: dict[str, Any] = Field(default_factory=dict)


class TtsHealth(BaseModel):
    """Honest service state; ``ok`` is the only ready-to-synthesize status."""

    status: Literal["ok", "loading", "error", "unavailable"] = "unavailable"
    voices: list[Any] = Field(default_factory=list)
    busy: bool = False
    detail: str | None = None


class TtsBackend(Protocol):
    """Protocol for TTS backends (explicit mock preview or a local Kokoro service)."""

    name: str

    async def health(self) -> TtsHealth: ...

    async def generate(self, req: TtsRequest, on_progress: ProgressFn) -> TtsResult: ...

    async def cancel(self) -> None: ...


def speech_duration_s(text: str, speed: float) -> float:
    """Model a plausible narration duration from words/syllables and speed."""
    words = [word for word in re.split(r"\s+", text) if word]
    if not words:
        words = [text.strip() or "speech"]
    syllables = 0
    for word in words:
        count = len(_VOWEL_GROUPS.findall(word))
        if len(word) > 18:
            count = max(count, len(word) // 8)
        syllables += max(1, min(24, count))
    seconds = (0.06 * len(words) + 0.17 * syllables) / max(speed, 0.01)
    return max(MIN_TTS_DURATION_S, min(MAX_TTS_DURATION_S, seconds))


def effective_tts_seed(req: TtsRequest) -> int:
    """Stable seed from text/voice/speed and the reference seed for previews."""
    payload = f"{req.text}|{req.voice}|{req.speed:.6f}"
    if req.reference_seed is not None:
        payload += f"|reference:{req.reference_seed}"
    if req.mock_clone_preview:
        payload += "|clone-preview"
    return int.from_bytes(hashlib.sha256(payload.encode("utf-8")).digest()[:4], "big")


def _voice_profile(req: TtsRequest, seed: int) -> tuple[float, tuple[float, float, float]]:
    if req.voice == MOCK_CLONE_PREVIEW_VOICE:
        material = req.reference_seed if req.reference_seed is not None else seed
    else:
        profile = _VOICE_PROFILES.get(req.voice)
        if profile is not None:
            return profile
        # Unknown ids only arise for an explicit mock preview of a selected
        # Kokoro voice; derive a stable placeholder character from the id.
        material = int.from_bytes(
            hashlib.sha256(req.voice.encode("utf-8")).digest()[:4], "big"
        )
    return (
        84.0 + (material % 130),
        (
            420.0 + ((material >> 8) % 420),
            800.0 + ((material >> 16) % 1100),
            2100.0 + ((material >> 24) % 1300),
        ),
    )


def _pack_sample(value: float) -> bytes:
    clipped = max(-1.0, min(1.0, value))
    return struct.pack("<h", int(round(clipped * 32767.0)))


def _syllable_pitch_ratio(index: int, seed: int) -> float:
    raw = (seed * 1103515245 + index * 12345) & 0x7FFFFFFF
    return 0.92 + (raw % 1000) / 1000.0 * 0.18


class MockTtsBackend:
    """Deterministic offline speech-like preview; never sold as neural speech."""

    name = "mock"

    def __init__(self, output_path: Path) -> None:
        self.output_path = output_path
        self._cancelled = asyncio.Event()

    async def health(self) -> TtsHealth:
        return TtsHealth(
            status="ok",
            voices=[dict(voice) for voice in MOCK_TTS_VOICES],
            busy=False,
            detail=None,
        )

    async def is_available(self) -> bool:
        return True

    async def cancel(self) -> None:
        self._cancelled.set()

    async def generate(self, req: TtsRequest, on_progress: ProgressFn) -> TtsResult:
        if self._cancelled.is_set():
            raise asyncio.CancelledError
        duration = speech_duration_s(req.text, req.speed)
        seed = effective_tts_seed(req)
        await on_progress(2, "planning")
        try:
            await self._render(req, duration, seed, on_progress)
        except BaseException:
            self._discard()
            raise
        metadata: dict[str, Any] = {
            "mock_speech": True,
            "mock": True,
            "synthetic": True,
            "seed": seed,
            "voice": req.voice,
            "speed": req.speed,
            "duration_s": duration,
        }
        if req.mock_clone_preview:
            metadata["mock_clone_preview"] = True
            metadata["experimental"] = True
        await on_progress(100, "done")
        return TtsResult(
            output_path=str(self.output_path),
            duration_s=duration,
            sample_rate=RATE,
            channels=CHANNELS,
            metadata=metadata,
        )

    async def _render(
        self,
        req: TtsRequest,
        duration_s: float,
        seed: int,
        on_progress: ProgressFn,
    ) -> None:
        total = max(1, int(round(duration_s * RATE)))
        syllables = max(
            1,
            sum(
                max(1, len(_VOWEL_GROUPS.findall(word)))
                for word in re.split(r"\s+", req.text)
                if word
            ),
        )
        syllable_samples = max(1.0, total / syllables)
        base_f0, (f1, f2, f3) = _voice_profile(req, seed)
        rng = random.Random(seed ^ 0x5EED5EED)
        phase1 = phase2 = phase3 = 0.0
        noise_state = 0.0
        fade_samples = max(1, int(0.010 * RATE))

        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.output_path.with_name(f"{self.output_path.name}.part")
        reported = 2
        try:
            with wave.open(str(temporary), "wb") as audio:
                audio.setparams(
                    (CHANNELS, SAMPLE_WIDTH, RATE, 0, "NONE", "not compressed")
                )
                for offset in range(0, total, _BLOCK_SAMPLES):
                    if self._cancelled.is_set():
                        raise asyncio.CancelledError
                    count = min(_BLOCK_SAMPLES, total - offset)
                    data = bytearray()
                    for index in range(offset, offset + count):
                        local = index / RATE
                        syllable = int(index / syllable_samples)
                        local_in_syllable = (
                            index - syllable * syllable_samples
                        ) / syllable_samples
                        attack = math.sin(math.pi * min(1.0, local_in_syllable / 0.86))
                        envelope = max(0.0, attack) ** 1.2
                        if local_in_syllable > 0.90:
                            envelope = 0.0
                        consonant = (
                            math.exp(-local_in_syllable / 0.045)
                            if local_in_syllable < 0.20
                            else 0.0
                        )
                        pitch_ratio = _syllable_pitch_ratio(syllable, seed)
                        pitch = base_f0 * pitch_ratio * (
                            1.0 + 0.018 * math.sin(_TAU * 4.5 * local)
                        )
                        phase1 = (phase1 + _TAU * f1 / RATE) % _TAU
                        phase2 = (phase2 + _TAU * f2 / RATE) % _TAU
                        phase3 = (phase3 + _TAU * f3 / RATE) % _TAU
                        noise_state += 0.35 * (rng.uniform(-1.0, 1.0) - noise_state)
                        voice = (
                            math.sin(phase1) * 0.32
                            + math.sin(phase2) * 0.17
                            + math.sin(phase3) * 0.08
                            + math.sin(_TAU * pitch * local) * 0.12
                        )
                        value = (
                            voice * envelope
                            + noise_state * consonant * 0.22
                            + noise_state * 0.006
                        )
                        fade = min(
                            1.0,
                            (index + 1) / fade_samples,
                            (total - index) / fade_samples,
                        )
                        data.extend(_pack_sample(value * max(0.0, fade)))
                    audio.writeframes(bytes(data))
                    percent = 5 + int(93 * min(1.0, (offset + count) / total))
                    if percent >= reported + 3 or offset + count >= total:
                        reported = percent
                        await on_progress(min(98, percent), "synthesizing")
                    await asyncio.sleep(0)
            if self._cancelled.is_set():
                raise asyncio.CancelledError
            temporary.replace(self.output_path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def _discard(self) -> None:
        self.output_path.unlink(missing_ok=True)
        self.output_path.with_name(f"{self.output_path.name}.part").unlink(missing_ok=True)
