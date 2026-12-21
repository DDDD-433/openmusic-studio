"""Phase 7 video assembly helpers: bounded uploads, FFmpeg plans, provenance inputs.

This module deliberately owns only pure/streaming pieces. The FastAPI routes and
the persisted job lifecycle live in ``main.py`` so the existing single-slot
patterns stay in one place.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from starlette.requests import Request

# §20 upload limits. These are module attributes so tests can shrink them.
VIDEO_IMAGE_MAX_BYTES = 20 * 1024 * 1024
VIDEO_FOOTAGE_MAX_BYTES = 200 * 1024 * 1024
VIDEO_MAX_IMAGES = 60
VIDEO_MAX_FOOTAGE = 10

IMAGE_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
FOOTAGE_MIME_EXTENSIONS = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
}
UPLOAD_MIME_EXTENSIONS = {**IMAGE_MIME_EXTENSIONS, **FOOTAGE_MIME_EXTENSIONS}

# 20-minute FFmpeg bound per §20.
VIDEO_RENDER_TIMEOUT_S = 20 * 60

_BOUNDARY = re.compile(r'boundary="?([^";,]+)"?', re.IGNORECASE)
_DISPOSITION_PARAM = r'(?:^|;)\s*{name}\*?=(?:"([^"]*)"|([^;]*))'


class VideoUploadError(ValueError):
    """A client-visible 422 for malformed / disallowed / oversized media."""


@dataclass(frozen=True)
class VideoLimits:
    image_bytes: int = VIDEO_IMAGE_MAX_BYTES
    footage_bytes: int = VIDEO_FOOTAGE_MAX_BYTES
    max_images: int = VIDEO_MAX_IMAGES
    max_footage: int = VIDEO_MAX_FOOTAGE

    @property
    def max_request_bytes(self) -> int:
        return (
            self.max_images * self.image_bytes
            + self.max_footage * self.footage_bytes
            + 1024 * 1024
        )


@dataclass
class VideoUploadFile:
    field_name: str
    filename: str
    mime: str
    kind: str
    path: Path
    size: int


def limit_text(value: int) -> str:
    if value >= 1024 * 1024:
        return f"{value // (1024 * 1024)} MiB"
    if value >= 1024:
        return f"{value // 1024} KiB"
    return f"{value} bytes"


def media_extension(mime: str) -> str | None:
    return UPLOAD_MIME_EXTENSIONS.get(mime)


def media_kind(mime: str) -> str | None:
    if mime in IMAGE_MIME_EXTENSIONS:
        return "image"
    if mime in FOOTAGE_MIME_EXTENSIONS:
        return "footage"
    return None


def verify_media_signature(path: Path, mime: str) -> bool:
    """Cheap magic-byte check so a text file cannot masquerade as an image."""
    try:
        with path.open("rb") as handle:
            head = handle.read(32)
    except OSError:
        return False
    if mime == "image/png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/jpeg":
        return head.startswith(b"\xff\xd8\xff")
    if mime == "image/webp":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if mime == "video/mp4":
        return len(head) >= 12 and head[4:8] == b"ftyp"
    if mime == "video/webm":
        return head.startswith(b"\x1a\x45\xdf\xa3")
    return False


def _disposition_param(disposition: str, name: str) -> str | None:
    match = re.search(_DISPOSITION_PARAM.format(name=name), disposition, re.IGNORECASE)
    if match is None:
        return None
    return match.group(1) if match.group(1) is not None else match.group(2)


def _parse_headers(blob: bytes) -> dict[str, str]:
    headers: dict[str, str] = {}
    for line in blob.decode("latin-1", errors="replace").split("\r\n"):
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers[key.strip().casefold()] = value.strip()
    return headers


class _BodyReader:
    """Incremental request-body reader that never buffers a whole media file."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream.__aiter__()
        self._buffer = bytearray()
        self._eof = False

    async def _fill(self) -> bool:
        while not self._eof:
            try:
                chunk = await self._stream.__anext__()
            except StopAsyncIteration:
                self._eof = True
                return False
            if chunk:
                self._buffer.extend(chunk)
                return True
        return False

    async def read_until(self, separator: bytes, limit: int) -> tuple[bytes, bool]:
        while True:
            index = self._buffer.find(separator)
            if index >= 0:
                data = bytes(self._buffer[:index])
                del self._buffer[: index + len(separator)]
                return data, True
            if len(self._buffer) > limit:
                return b"", False
            if not await self._fill():
                return b"", False

    async def stream_until(
        self,
        separator: bytes,
        sink: Any,
        cap: int,
        label: str,
    ) -> int:
        total = 0
        keep = max(0, len(separator) - 1)
        while True:
            index = self._buffer.find(separator)
            if index >= 0:
                chunk = bytes(self._buffer[:index])
                if total + len(chunk) > cap:
                    raise VideoUploadError(f"{label} is larger than the {limit_text(cap)} limit")
                if chunk:
                    sink(chunk)
                total += len(chunk)
                del self._buffer[: index + len(separator)]
                return total
            if len(self._buffer) > keep:
                write_length = len(self._buffer) - keep
                chunk = bytes(self._buffer[:write_length])
                if total + len(chunk) > cap:
                    raise VideoUploadError(f"{label} is larger than the {limit_text(cap)} limit")
                sink(chunk)
                total += len(chunk)
                del self._buffer[:write_length]
            if not await self._fill():
                raise VideoUploadError("Malformed multipart upload")

    async def take(self, count: int) -> bytes | None:
        while len(self._buffer) < count:
            if not await self._fill():
                return None
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data


async def read_video_multipart(
    request: Request,
    tmp_dir: Path,
    limits: VideoLimits,
) -> tuple[dict[str, str], list[VideoUploadFile]]:
    """Stream a multipart upload, enforcing per-file caps before writing past them."""
    content_type = request.headers.get("content-type", "")
    if "multipart/form-data" not in content_type.casefold():
        raise VideoUploadError("Expected a multipart/form-data video upload")
    match = _BOUNDARY.search(content_type)
    if match is None:
        raise VideoUploadError("Malformed multipart upload")
    boundary = b"--" + match.group(1).strip().encode("latin-1")
    delimiter = b"\r\n" + boundary

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limits.max_request_bytes:
        raise VideoUploadError(
            f"Upload is larger than the {limit_text(limits.max_request_bytes)} video upload limit"
        )

    reader = _BodyReader(request.stream())
    preamble, ok = await reader.read_until(boundary + b"\r\n", 1024 * 1024)
    if not ok:
        raise VideoUploadError("Malformed multipart upload")

    fields: dict[str, str] = {}
    files: list[VideoUploadFile] = []
    image_parts = 0
    footage_parts = 0
    while True:
        header_blob, ok = await reader.read_until(b"\r\n\r\n", 16 * 1024)
        if not ok:
            raise VideoUploadError("Malformed multipart upload")
        headers = _parse_headers(header_blob)
        disposition = headers.get("content-disposition", "")
        field_name = _disposition_param(disposition, "name") or "file"
        filename = _disposition_param(disposition, "filename")
        if filename is None:
            if len(fields) >= 32:
                raise VideoUploadError("Too many form fields in the upload")
            value, ok = await reader.read_until(delimiter, 8 * 1024)
            if not ok:
                raise VideoUploadError("Malformed multipart upload")
            fields[field_name] = value.decode("utf-8", errors="replace")
        else:
            mime = headers.get("content-type", "").split(";", 1)[0].strip().casefold()
            kind = media_kind(mime)
            extension = media_extension(mime)
            if kind is None or extension is None:
                display = mime or "unknown"
                raise VideoUploadError(
                    f"File type '{display}' is not allowed for video uploads"
                )
            if kind == "image":
                if image_parts >= limits.max_images:
                    raise VideoUploadError(
                        f"Too many image files in one upload "
                        f"(maximum {limits.max_images})"
                    )
                image_parts += 1
            else:
                if footage_parts >= limits.max_footage:
                    raise VideoUploadError(
                        f"Too many footage files in one upload "
                        f"(maximum {limits.max_footage})"
                    )
                footage_parts += 1
            cap = limits.image_bytes if kind == "image" else limits.footage_bytes
            label = "Image" if kind == "image" else "Footage clip"
            target = tmp_dir / f"part-{len(files)}{extension}"
            with target.open("wb") as handle:
                size = await reader.stream_until(delimiter, handle.write, cap, label)
            if size == 0:
                raise VideoUploadError("Uploaded file is empty")
            if not verify_media_signature(target, mime):
                raise VideoUploadError(
                    f"Uploaded file does not look like a valid {mime} file"
                )
            files.append(
                VideoUploadFile(
                    field_name=field_name,
                    filename=filename,
                    mime=mime,
                    kind=kind,
                    path=target,
                    size=size,
                )
            )

        marker = await reader.take(2)
        if marker is None:
            raise VideoUploadError("Malformed multipart upload")
        if marker == b"--":
            break
        if marker != b"\r\n":
            raise VideoUploadError("Malformed multipart upload")
    return fields, files


def format_seconds(value: float) -> str:
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return text or "0"


@dataclass
class VideoRenderPlan:
    args: list[str]
    filter_complex: str
    ducking_applied: bool
    loudness_applied: bool
    loudness_skipped_reason: str | None
    timeline_s: float | None
    visual_source: str
    image_durations: list[float] = field(default_factory=list)


LOUDNESS_MIN_TIMELINE_S = 3.0


def _visual_chain(width: int, height: int, fps: int) -> str:
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
        "setsar=1,"
        f"fps={fps},"
        "format=yuv420p"
    )


def _audio_chain(index: int) -> str:
    return (
        f"[{index}:a]aformat=sample_fmts=fltp:sample_rates=48000:"
        "channel_layouts=stereo"
        f"[a{index}]"
    )


def _concat_audio(labels: list[str], name: str, chains: list[str]) -> str | None:
    if not labels:
        return None
    if len(labels) == 1:
        chains.append(f"[{labels[0]}]anull[{name}]")
    else:
        joined = "".join(f"[{label}]" for label in labels)
        chains.append(
            f"{joined}concat=n={len(labels)}:v=0:a=1[{name}]"
        )
    return name


def build_video_ffmpeg_args(
    *,
    image_paths: list[Path],
    image_durations: list[float],
    footage_path: Path | None,
    narration_paths: list[Path],
    music_paths: list[Path],
    sfx_paths: list[Path],
    timeline_s: float | None,
    resolution: str,
    fps: int,
    duck_music: bool,
    normalize_loudness: bool,
    output_path: Path,
) -> VideoRenderPlan:
    """Build the exact FFmpeg argv (without the executable) for one §20 render."""
    width_text, height_text = resolution.casefold().split("x", 1)
    width, height = int(width_text), int(height_text)
    if image_paths and footage_path is not None:
        raise ValueError("A render has one visual source")
    if not image_paths and footage_path is None:
        raise ValueError("A render needs a visual source")
    if image_paths and len(image_paths) != len(image_durations):
        raise ValueError("Every image needs a duration")

    args = [
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-nostats",
    ]
    if image_paths:
        for path, duration in zip(image_paths, image_durations, strict=True):
            args.extend(
                [
                    "-loop",
                    "1",
                    "-framerate",
                    str(fps),
                    "-t",
                    format_seconds(duration),
                    "-i",
                    str(path),
                ]
            )
        visual_inputs = len(image_paths)
        visual_source = "images"
    else:
        assert footage_path is not None
        if timeline_s is not None:
            args.extend(["-stream_loop", "-1"])
        args.extend(["-i", str(footage_path)])
        visual_inputs = 1
        visual_source = "footage"

    audio_paths = [*narration_paths, *music_paths, *sfx_paths]
    for path in audio_paths:
        args.extend(["-i", str(path)])

    chains: list[str] = []
    visual_chain = _visual_chain(width, height, fps)
    visual_labels = [f"v{index}" for index in range(visual_inputs)]
    for index, label in enumerate(visual_labels):
        chains.append(f"[{index}:v]{visual_chain}[{label}]")
    if len(visual_labels) == 1:
        visual_label = visual_labels[0]
    else:
        joined = "".join(f"[{label}]" for label in visual_labels)
        chains.append(
            f"{joined}concat=n={len(visual_labels)}:v=1:a=0[v]"
        )
        visual_label = "v"

    next_index = visual_inputs
    for _ in audio_paths:
        chains.append(_audio_chain(next_index))
        next_index += 1

    narration_labels = [f"a{visual_inputs + index}" for index in range(len(narration_paths))]
    music_offset = visual_inputs + len(narration_paths)
    music_labels = [f"a{music_offset + index}" for index in range(len(music_paths))]
    sfx_offset = music_offset + len(music_paths)
    sfx_labels = [f"a{sfx_offset + index}" for index in range(len(sfx_paths))]

    narration = _concat_audio(narration_labels, "narration", chains)
    music = _concat_audio(music_labels, "music", chains)
    sfx = _concat_audio(sfx_labels, "sfx", chains)

    voice: str | None
    if narration and sfx:
        chains.append(
            f"[{narration}][{sfx}]amix=inputs=2:duration=longest:normalize=0[voice]"
        )
        voice = "voice"
    else:
        voice = narration or sfx

    ducking_applied = False
    if duck_music and voice is not None and music is not None:
        chains.append(f"[{voice}]asplit=2[voice_mix][voice_key]")
        voice_key = "voice_key"
        music_for_duck = music
        if timeline_s is not None and timeline_s > 0:
            timeline_label = format_seconds(timeline_s)
            chains.append(
                f"[voice_key]apad=whole_dur={timeline_label}[voice_key_pad]"
            )
            chains.append(
                f"[voice_key_pad]atrim=0:{timeline_label}[voice_key_timed]"
            )
            voice_key = "voice_key_timed"
            chains.append(
                f"[{music}]apad=whole_dur={timeline_label},"
                f"atrim=0:{timeline_label}[music_timed]"
            )
            music_for_duck = "music_timed"
        chains.append(
            f"[{music_for_duck}][{voice_key}]sidechaincompress="
            "threshold=0.05:ratio=8:attack=20:release=500[music_ducked]"
        )
        voice_final, music_final = "voice_mix", "music_ducked"
        ducking_applied = True
    else:
        voice_final, music_final = voice, music

    if voice_final and music_final:
        chains.append(
            f"[{voice_final}][{music_final}]amix="
            "inputs=2:duration=longest:normalize=0[premix]"
        )
        premix: str | None = "premix"
    else:
        premix = voice_final or music_final

    if (
        premix is not None
        and timeline_s is not None
        and timeline_s > 0
    ):
        timeline_label = format_seconds(timeline_s)
        chains.append(f"[{premix}]atrim=0:{timeline_label}[premix_timed]")
        premix = "premix_timed"

    loudness_applied = False
    loudness_skipped_reason: str | None = None
    final_audio: str | None = None
    if premix is not None:
        if normalize_loudness:
            if timeline_s is not None and timeline_s >= LOUDNESS_MIN_TIMELINE_S:
                chains.append(f"[{premix}]loudnorm=I=-16:TP=-1.5:LRA=11[mix]")
                final_audio = "mix"
                loudness_applied = True
            else:
                loudness_skipped_reason = "timeline < 3 s"
                final_audio = premix
        else:
            final_audio = premix

    filter_complex = ";".join(chains)
    args.extend(["-filter_complex", filter_complex])
    args.extend(["-map", f"[{visual_label}]"])
    if final_audio is not None:
        args.extend(["-map", f"[{final_audio}]"])
    args.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
        ]
    )
    if final_audio is not None:
        args.extend(["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
    args.extend(["-movflags", "+faststart"])
    if timeline_s is not None and timeline_s > 0:
        args.extend(["-t", format_seconds(timeline_s)])
    args.extend(["-f", "mp4", "-y", str(output_path)])
    return VideoRenderPlan(
        args=args,
        filter_complex=filter_complex,
        ducking_applied=ducking_applied,
        loudness_applied=loudness_applied,
        loudness_skipped_reason=loudness_skipped_reason,
        timeline_s=timeline_s,
        visual_source=visual_source,
        image_durations=list(image_durations),
    )
