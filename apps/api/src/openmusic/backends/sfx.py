"""SFX backend protocol and the deterministic mock renderer (Phase 5).

The mock renderer is the default: it synthesizes deterministic noise/sweep
envelopes, never claims to be MOSS-SoundEffect, and marks its output with
``mock_sfx`` metadata so the UI and exports can say so honestly.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import random
import struct
import wave
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from openmusic.backends.base import ProgressFn

RATE = 24000
CHANNELS = 1
SAMPLE_WIDTH = 2
MAX_VARIANTS = 4
MAX_DURATION_S = 30.0
_MIN_DURATION_S = 1.0
_BLOCK_SAMPLES = 4096
_TAU = 2.0 * math.pi


class SfxRequest(BaseModel):
    """Typed SFX job request handed to SfxBackend implementations."""

    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=2000)
    duration_s: float = Field(default=10.0, ge=_MIN_DURATION_S, le=MAX_DURATION_S)
    seed: int | None = Field(default=None, ge=0, le=2147483647)
    variants: int = Field(default=1, ge=1, le=MAX_VARIANTS)
    steps: int | None = Field(default=None, ge=1, le=200)
    cfg_scale: float | None = Field(default=None, gt=0.0, le=20.0)


class SfxResultVariant(BaseModel):
    """One rendered SFX file. Index 0 mirrors the primary SfxResult fields."""

    output_path: str
    duration_s: float
    seed: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SfxResult(BaseModel):
    output_path: str
    duration_s: float
    sample_rate: int
    channels: int
    seed: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    variants: list[SfxResultVariant] = Field(default_factory=list)


class SfxBackend(Protocol):
    """Protocol for SFX generators (mock preview or a local MOSS service)."""

    name: str

    async def is_available(self) -> bool: ...

    async def generate(self, req: SfxRequest, on_progress: ProgressFn) -> SfxResult: ...

    async def cancel(self) -> None: ...


def variant_paths(path: Path, count: int) -> list[Path]:
    paths = [path]
    for index in range(1, count):
        paths.append(path.with_name(f"{path.stem}.variant-{index}{path.suffix}"))
    return paths


def effective_seed(req: SfxRequest) -> int:
    """Explicit seed wins; otherwise derive a stable seed from the request."""
    if req.seed is not None:
        return int(req.seed)
    digest = hashlib.sha256(
        f"{req.prompt}|{req.duration_s:.6f}|{req.steps}|{req.cfg_scale}".encode()
    ).digest()
    return int.from_bytes(digest[:4], "big")


def _pack_sample(value: float) -> bytes:
    clipped = max(-1.0, min(1.0, value))
    return struct.pack("<h", int(round(clipped * 32767.0)))


def _envelope(seed: int, duration_s: float) -> tuple[list[float], int]:
    """Build a deterministic sequence of transient/swell envelopes."""
    rng = random.Random(seed)
    total = max(1, int(round(duration_s * RATE)))
    envelope = [0.0] * total
    count = 2 + (seed % 3)
    for _ in range(count):
        start_s = rng.uniform(0.0, max(0.0, duration_s - 0.08))
        length_s = min(
            max(0.08, duration_s - start_s),
            rng.uniform(0.10, max(0.12, min(duration_s, 1.2))),
        )
        attack_s = rng.uniform(0.002, max(0.004, min(0.08, length_s / 3)))
        decay_s = max(0.03, length_s * rng.uniform(0.35, 0.9))
        start = int(start_s * RATE)
        length = max(1, int(length_s * RATE))
        for offset in range(length):
            local = offset / RATE
            rise = 1.0 - math.exp(-local / attack_s)
            fall = math.exp(-local / decay_s)
            envelope[start + offset] += rise * fall
    peak = max(envelope) if envelope else 0.0
    if peak > 0.0:
        envelope = [min(1.0, value / peak) for value in envelope]
    return envelope, total


def _render_block(
    *,
    envelope: list[float],
    offset: int,
    count: int,
    seed: int,
    duration_s: float,
    noise_state: float,
    phase: float,
    rng: random.Random,
) -> tuple[bytes, float, float]:
    """Render one PCM block; returns bytes plus filter/phase state."""
    data = bytearray()
    base_frequency = 130.0 + (seed % 420)
    glide = 1.0 + 2.2 * (((seed >> 8) % 100) / 100.0)
    brightness = 0.08 + 0.30 * (((seed >> 16) % 100) / 100.0)
    fade_samples = max(1, int(0.025 * RATE))
    total = len(envelope)
    for index in range(offset, offset + count):
        local = index / RATE
        # Colored noise bed: gives every clip a continuous non-silent floor.
        noise_state += brightness * (rng.uniform(-1.0, 1.0) - noise_state)
        frequency = base_frequency * (glide ** (local / max(duration_s, 1e-9)))
        phase += _TAU * frequency / RATE
        if phase > _TAU:
            phase -= _TAU
        swell = 0.14 + 0.86 * envelope[index]
        fade = min(1.0, (index + 1) / fade_samples, (total - index) / fade_samples)
        value = (
            noise_state * swell * 0.62
            + math.sin(phase) * envelope[index] * 0.30
            + math.sin(_TAU * 55.0 * local) * envelope[index] * 0.08
        )
        data.extend(_pack_sample(value * max(0.0, min(1.0, fade))))
    return bytes(data), noise_state, phase


class MockSfxBackend:
    """Deterministic offline SFX preview; never presented as real model output."""

    name = "mock"

    def __init__(self, output_path: Path) -> None:
        self.output_path = output_path
        self._cancelled = asyncio.Event()

    async def is_available(self) -> bool:
        return True

    async def cancel(self) -> None:
        self._cancelled.set()

    async def generate(self, req: SfxRequest, on_progress: ProgressFn) -> SfxResult:
        if req.variants < 1:
            raise RuntimeError("Variant count must be at least 1")
        if self._cancelled.is_set():
            raise asyncio.CancelledError
        paths = variant_paths(self.output_path, req.variants)
        base_seed = effective_seed(req)
        variants: list[SfxResultVariant] = []
        await on_progress(2, "planning")
        try:
            for index, path in enumerate(paths):
                if self._cancelled.is_set():
                    raise asyncio.CancelledError
                seed = base_seed + index
                start_pct = 3 + int(90 * index / req.variants)
                end_pct = 3 + int(90 * (index + 1) / req.variants)
                await on_progress(start_pct, "synthesizing")
                await self._render(
                    req, path, seed, start_pct, end_pct, on_progress
                )
                if self._cancelled.is_set():
                    raise asyncio.CancelledError
                variants.append(
                    SfxResultVariant(
                        output_path=str(path),
                        duration_s=req.duration_s,
                        seed=seed,
                        metadata={
                            "mock_sfx": True,
                            "mock": True,
                            "synthetic": True,
                            "seed": seed,
                        },
                    )
                )
        except BaseException:
            self._discard(paths)
            raise
        await on_progress(100, "done")
        primary = variants[0]
        return SfxResult(
            output_path=primary.output_path,
            duration_s=primary.duration_s,
            sample_rate=RATE,
            channels=CHANNELS,
            seed=primary.seed,
            metadata=primary.metadata,
            variants=variants if len(variants) > 1 else [],
        )

    async def _render(
        self,
        req: SfxRequest,
        path: Path,
        seed: int,
        start_pct: int,
        end_pct: int,
        on_progress: ProgressFn,
    ) -> None:
        envelope, total = _envelope(seed, req.duration_s)
        rng = random.Random(seed ^ 0x9E3779B9)
        noise_state = 0.0
        phase = 0.0
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.part")
        reported = start_pct
        step = max(1, (end_pct - start_pct) // 8)
        try:
            with wave.open(str(temporary), "wb") as audio:
                audio.setparams(
                    (CHANNELS, SAMPLE_WIDTH, RATE, 0, "NONE", "not compressed")
                )
                for offset in range(0, total, _BLOCK_SAMPLES):
                    if self._cancelled.is_set():
                        raise asyncio.CancelledError
                    count = min(_BLOCK_SAMPLES, total - offset)
                    block, noise_state, phase = _render_block(
                        envelope=envelope,
                        offset=offset,
                        count=count,
                        seed=seed,
                        duration_s=req.duration_s,
                        noise_state=noise_state,
                        phase=phase,
                        rng=rng,
                    )
                    audio.writeframes(block)
                    percent = start_pct + int(
                        (end_pct - start_pct) * min(1.0, (offset + count) / total)
                    )
                    if percent >= reported + step or (offset + count >= total):
                        reported = percent
                        await on_progress(percent, "synthesizing")
                    await asyncio.sleep(0)
            if self._cancelled.is_set():
                raise asyncio.CancelledError
            temporary.replace(path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    @staticmethod
    def _discard(paths: list[Path]) -> None:
        for path in paths:
            path.unlink(missing_ok=True)
            path.with_name(f"{path.name}.part").unlink(missing_ok=True)
