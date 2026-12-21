"""A deterministic, offline audio generator used for the Phase 0 demo."""

import asyncio
import hashlib
import math
import struct
import wave
from pathlib import Path

from openmusic.backends.base import (
    MusicRequest,
    MusicResult,
    MusicResultVariant,
    ProgressFn,
)

RATE = 8000
CHANNELS = 1
SAMPLE_WIDTH = 2
# Keeps the demo tone at the same level as the Phase 0 mock output.
AMPLITUDE = 8000 / 32768
_HARMONICS = (1.0, 1.25, 1.5)


def _data_offset(raw: bytes) -> int:
    """Return the byte offset of the audio payload inside a RIFF/WAVE file."""
    if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise ValueError("not a RIFF/WAVE file")
    position = 12
    while position + 8 <= len(raw):
        chunk = raw[position : position + 4]
        size = struct.unpack_from("<I", raw, position + 4)[0]
        if chunk == b"data":
            return position + 8
        position += 8 + size + (size & 1)
    raise ValueError("missing data chunk")


def _pack_sample(value: float, sample_width: int) -> bytes:
    if sample_width == 1:
        return bytes((max(0, min(255, int(round(128 + value * 127)))),))
    if sample_width == 2:
        return struct.pack("<h", max(-32768, min(32767, int(round(value * 32767)))))
    if sample_width == 3:
        return max(-8388608, min(8388607, int(round(value * 8388607)))).to_bytes(
            3, "little", signed=True
        )
    return struct.pack("<i", max(-2147483648, min(2147483647, int(round(value * 2147483647)))))


def _tone_frames(
    seed: int,
    offset_s: float,
    duration_s: float,
    rate: int = RATE,
    channels: int = CHANNELS,
    sample_width: int = SAMPLE_WIDTH,
) -> bytes:
    """Deterministic tone for `duration_s` seconds starting at `offset_s`."""
    root = 220 * (2 ** ((seed % 12) / 12))
    total = max(0, int(round(duration_s * rate)))
    data = bytearray()
    for index in range(total):
        local = index / rate
        envelope = max(0.0, min(1.0, local * 4, (duration_s - local) * 4))
        value = sum(math.sin(2 * math.pi * root * f * (offset_s + local)) for f in _HARMONICS)
        sample = _pack_sample(envelope * value / len(_HARMONICS) * AMPLITUDE, sample_width)
        data.extend(sample * channels)
    return bytes(data)


def _write_tone(
    path: Path,
    duration_s: float,
    seed: int,
    rate: int = RATE,
    channels: int = CHANNELS,
    sample_width: int = SAMPLE_WIDTH,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setparams((channels, sample_width, rate, 0, "NONE", "not compressed"))
        out.writeframes(_tone_frames(seed, 0.0, duration_s, rate, channels, sample_width))


class _SourceAudio:
    """PCM WAV source used by repaint and extend."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self.raw = path.read_bytes()
            with wave.open(str(path), "rb") as wav:
                self.channels = wav.getnchannels()
                self.sample_width = wav.getsampwidth()
                self.rate = wav.getframerate()
                self.frames = wav.getnframes()
                self.frame_bytes = wav.readframes(self.frames)
            self.data_offset = _data_offset(self.raw)
        except (OSError, EOFError, wave.Error, ValueError) as exc:
            raise RuntimeError(f"Cannot read source audio '{path.name}': {exc}") from exc
        if self.sample_width not in (1, 2, 3, 4):
            raise RuntimeError(f"Unsupported PCM sample width in '{path.name}'")
        self.frame_size = self.channels * self.sample_width
        if self.data_offset + len(self.frame_bytes) > len(self.raw):
            raise RuntimeError(f"Truncated audio data in '{path.name}'")

    @property
    def duration_s(self) -> float:
        return self.frames / self.rate


def _reference_bytes(path_value: str | None) -> bytes:
    if not path_value:
        raise RuntimeError("Cover requires reference audio")
    path = Path(path_value)
    try:
        return path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"Cannot read reference audio '{path.name}': {exc}") from exc


def _source_audio(req: MusicRequest) -> _SourceAudio:
    if not req.reference_audio_path:
        raise RuntimeError(f"{req.task.capitalize()} requires source audio")
    return _SourceAudio(Path(req.reference_audio_path))


def _repaint(source: _SourceAudio, req: MusicRequest, seed: int, path: Path) -> float:
    start = req.repaint_start_s
    end = req.repaint_end_s
    if start is None or end is None:
        raise RuntimeError("Repaint requires a start and end time")
    if start < 0 or end <= start or end > source.duration_s + 1e-9:
        raise RuntimeError("Repaint region is outside the source audio")
    start_frame = min(source.frames, int(round(start * source.rate)))
    end_frame = min(source.frames, int(round(end * source.rate)))
    region = _tone_frames(
        seed,
        start_frame / source.rate,
        (end_frame - start_frame) / source.rate,
        source.rate,
        source.channels,
        source.sample_width,
    )
    start_byte = source.data_offset + start_frame * source.frame_size
    end_byte = start_byte + len(region)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(source.raw[:start_byte] + region + source.raw[end_byte:])
    return source.duration_s


def _extend(source: _SourceAudio, req: MusicRequest, seed: int, path: Path) -> float:
    extra = req.extend_by_s
    if extra is None or extra <= 0:
        raise RuntimeError("Extend requires a positive duration")
    extra_frames = _tone_frames(
        seed,
        source.duration_s,
        extra,
        source.rate,
        source.channels,
        source.sample_width,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setparams(
            (source.channels, source.sample_width, source.rate, 0, "NONE", "not compressed")
        )
        out.writeframes(source.frame_bytes + extra_frames)
    return source.duration_s + extra


class MockBackend:
    name = "mock"

    def __init__(self, output_path: Path):
        self.output_path = output_path
        self.cancelled = False

    async def is_available(self) -> bool:
        return True

    async def cancel(self) -> None:
        self.cancelled = True

    def output_paths(self, count: int) -> list[Path]:
        paths = [self.output_path]
        for index in range(1, count):
            paths.append(
                self.output_path.with_name(
                    f"{self.output_path.stem}.variant-{index}{self.output_path.suffix}"
                )
            )
        return paths

    async def generate(self, req: MusicRequest, on_progress: ProgressFn) -> MusicResult:
        if req.variants < 1:
            raise RuntimeError("Variant count must be at least 1")
        for progress in range(0, 100, 10):
            if self.cancelled:
                raise asyncio.CancelledError
            stage = "planning" if progress < 20 else "diffusion" if progress < 80 else "decoding"
            await on_progress(progress, stage)
            await asyncio.sleep(0.25)
        paths = self.output_paths(req.variants)
        try:
            variants, rate, channels = await asyncio.to_thread(self._render, req, paths)
        except Exception:
            self._discard(paths)
            raise
        if self.cancelled:
            self._discard(paths)
            raise asyncio.CancelledError
        await on_progress(100, "done")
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

    def _render(
        self, req: MusicRequest, paths: list[Path]
    ) -> tuple[list[MusicResultVariant], int, int]:
        seed_base = self._seed_base(req)
        if req.task == "cover":
            reference = _reference_bytes(req.reference_audio_path)
            seed_base = int.from_bytes(
                hashlib.sha256(reference + req.prompt.encode()).digest()[:4], "big"
            )
            duration = max(1.0, float(round(req.duration_s)))
            rate, channels = RATE, CHANNELS
            for index, path in enumerate(paths):
                _write_tone(path, duration, seed_base + index)
            return (
                [
                    MusicResultVariant(
                        output_path=str(path),
                        duration_s=duration,
                        seed=seed_base + index,
                        metadata={"mock_task": "cover"},
                    )
                    for index, path in enumerate(paths)
                ],
                rate,
                channels,
            )
        if req.task in {"repaint", "extend"}:
            source = _source_audio(req)
            variants: list[MusicResultVariant] = []
            for index, path in enumerate(paths):
                seed = seed_base + index
                if req.task == "repaint":
                    duration = _repaint(source, req, seed, path)
                else:
                    duration = _extend(source, req, seed, path)
                variants.append(
                    MusicResultVariant(
                        output_path=str(path),
                        duration_s=duration,
                        seed=seed,
                        metadata={"mock_task": req.task},
                    )
                )
            return variants, source.rate, source.channels
        duration = max(1, req.duration_s)
        for index, path in enumerate(paths):
            _write_tone(path, duration, seed_base + index)
        return (
            [
                MusicResultVariant(
                    output_path=str(path),
                    duration_s=float(duration),
                    seed=seed_base + index,
                    metadata={},
                )
                for index, path in enumerate(paths)
            ],
            RATE,
            CHANNELS,
        )

    @staticmethod
    def _seed_base(req: MusicRequest) -> int:
        if req.seed is not None:
            return req.seed
        key = req.prompt
        if req.task == "repaint":
            key += f"|{req.repaint_start_s}|{req.repaint_end_s}"
        return int.from_bytes(hashlib.sha256(key.encode()).digest()[:4], "big")

    @staticmethod
    def _discard(paths: list[Path]) -> None:
        for path in paths:
            path.unlink(missing_ok=True)
