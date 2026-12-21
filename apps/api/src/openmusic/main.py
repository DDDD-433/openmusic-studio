"""Local-first music API."""

import argparse
import asyncio
import hashlib
import ipaddress
import json
import logging
import math
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import wave
from collections.abc import Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, date, datetime
from logging.config import dictConfig
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlparse, urlsplit
from uuid import uuid4

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from platformdirs import user_data_dir
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy.engine import Engine
from sqlmodel import Field as DBField
from sqlmodel import Session, SQLModel, create_engine, select

from openmusic.backends.acestep import AcestepBackend, _http_error, _local_url
from openmusic.backends.base import MusicBackend, MusicRequest, MusicResult, MusicResultVariant
from openmusic.backends.mock import MockBackend
from openmusic.backends.sfx import (
    MockSfxBackend,
    SfxBackend,
    SfxRequest,
    SfxResult,
    SfxResultVariant,
    variant_paths,
)
from openmusic.backends.sfx_moss import (
    MOSS_SFX_INSTALL_HINT,
    MossSfxBackend,
    moss_sfx_url,
)
from openmusic.backends.stems import (
    DEMUCS_INSTALL_HINT,
    STEM_NAMES,
    DemucsStemBackend,
    StemBackend,
    demucs_path,
)
from openmusic.backends.tts import (
    MOCK_CLONE_PREVIEW_VOICE,
    MOCK_TTS_VOICE_IDS,
    MOCK_TTS_VOICES,
    SPEECH_ARTICLE_50_DISCLOSURE,
    MockTtsBackend,
    TtsBackend,
    TtsHealth,
    TtsRequest,
)
from openmusic.backends.tts_kokoro import (
    KOKORO_TTS_INSTALL_HINT,
    KOKORO_TTS_LOADING_HINT,
    KokoroTtsBackend,
    kokoro_url,
    kokoro_voice_items,
)
from openmusic.backends.vocal import (
    SOULX_VOICE_ID,
    VOCAL_CLONE_CONSENT_STATEMENT,
    VOCAL_CLONE_REAL_CONSENT_STATEMENT,
    VocalNote,
    VocalNoteOverride,
    VocalRequest,
    asset_content_sha256,
    is_soulx_voice,
    normalize_reference_language,
)
from openmusic.backends.vocal_mock import (
    MAX_MIDI_BYTES,
    MOCK_VOICE_PRESETS,
    VOICE_IDS,
    MidiParseError,
    MockVocalBackend,
    parse_midi,
)
from openmusic.backends.vocal_soulx import (
    SOULX_INSTALL_HINT,
    SOULX_LOADING_HINT,
    SoulxConsent,
    SoulxHealth,
    SoulxVocalBackend,
    soulx_url,
)
from openmusic.video_assembly import (
    VIDEO_FOOTAGE_MAX_BYTES,
    VIDEO_IMAGE_MAX_BYTES,
    VIDEO_MAX_FOOTAGE,
    VIDEO_MAX_IMAGES,
    VIDEO_RENDER_TIMEOUT_S,
    VideoLimits,
    VideoRenderPlan,
    VideoUploadError,
    build_video_ffmpeg_args,
    media_extension,
    read_video_multipart,
)

# Process override for POST /api/backend; None reads OPENMUSIC_MUSIC_BACKEND.
_music_backend_override: str | None = None

EXTEND_UNSUPPORTED_MESSAGE = (
    "Extend is not supported by the selected model. ACE-Step 'complete' tasks need a "
    "base checkpoint; try a new generation instead."
)

LORA_UNAVAILABLE_MESSAGE = "LoRA training requires the local ACE-Step server (start it and retry)"
LORA_TURBO_ONLY_MESSAGE = (
    "LoRA training requires the ACE-Step 2B turbo checkpoint. "
    "Stop ACE-Step, reinitialize without XL/base/SFT weights, and retry."
)
LORA_QUANTIZATION_STATUS_ERROR = (
    "LoRA training needs a non-quantized DiT. Restart ACE-Step without INT8 quantization and retry."
)
LORA_OOM_STATUS_ERROR = (
    "CUDA ran out of memory during LoRA training. On a 12 GB GPU use clips ≤60 s, "
    "keep train_batch_size=1, close other GPU apps, or use a GPU with 16 GB+ VRAM."
)
ACESTEP_WORKDIR_CONFLICT_MESSAGE = (
    "ACE-Step only permits training directories inside its own working directory. "
    "Set OPENMUSIC_ACESTEP_WORKDIR to your ACE-Step directory (where uv run acestep-api runs), "
    "or launch OpenMusic with OPENMUSIC_DATA_DIR inside that directory, and retry."
)

FFMPEG_MISSING_MESSAGE = (
    "FFmpeg isn't installed. Export to WAV still works; MP3 and stems need FFmpeg."
)

STEM_MODEL_ID = "demucs-htdemucs"

SFX_LIBRARY_PROJECT_ID = "sfx-library"
SFX_LIBRARY_PROJECT_NAME = "Sound Effects"
SFX_BACKEND_SELECTION_ERROR = "OPENMUSIC_SFX_BACKEND must be mock or moss"

TTS_LIBRARY_PROJECT_ID = "tts-library"
TTS_LIBRARY_PROJECT_NAME = "Narration"
TTS_BACKEND_SELECTION_ERROR = "OPENMUSIC_TTS_BACKEND must be kokoro or mock"
DEFAULT_TTS_MODEL_ID = "kokoro-82m"
TTS_CLONE_UNAVAILABLE_MESSAGE = (
    "No voice-cloning backend is integrated in this release"
)
# Kokoro voicepack ids look like ``af_heart``. An EXPLICIT mock preview may keep
# the currently selected Kokoro voice id (honestly labeled mock_speech) instead
# of dead-ending because the mock preset list uses different ids.
_KOKORO_VOICE_ID = re.compile(r"^[a-z]{2}_[a-z0-9_]+$")


def now() -> datetime:
    return datetime.now(UTC)


def uid() -> str:
    return str(uuid4())


class Project(SQLModel, table=True):
    id: str = DBField(default_factory=uid, primary_key=True)
    name: str
    settings_json: str = "{}"
    created_at: datetime = DBField(default_factory=now)
    updated_at: datetime = DBField(default_factory=now)


class Song(SQLModel, table=True):
    id: str = DBField(default_factory=uid, primary_key=True)
    project_id: str = DBField(index=True)
    title: str
    prompt: str
    lyrics: str | None = None
    instrumental: bool = False
    model_id: str
    cover_asset_id: str | None = None
    created_at: datetime = DBField(default_factory=now)
    updated_at: datetime = DBField(default_factory=now)


class Generation(SQLModel, table=True):
    id: str = DBField(default_factory=uid, primary_key=True)
    song_id: str = DBField(index=True)
    version: int
    status: str = "queued"
    progress: int = 0
    stage: str = "queued"
    input_json: str
    output_json: str | None = None
    error: str | None = None
    seed: int | None = None
    label: str | None = DBField(default=None, max_length=200)
    favorite: bool = False
    created_at: datetime = DBField(default_factory=now)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    cancel_requested: bool = False


class Asset(SQLModel, table=True):
    id: str = DBField(default_factory=uid, primary_key=True)
    project_id: str
    song_id: str | None = None
    generation_id: str | None = None
    kind: str
    path: str
    mime: str
    duration_s: float | None = None
    metadata_json: str = "{}"
    created_at: datetime = DBField(default_factory=now)


class LicenseAcceptance(SQLModel, table=True):
    id: str = DBField(default_factory=uid, primary_key=True)
    model_id: str
    project_id: str | None = None
    license_hash: str
    accepted_at: datetime = DBField(default_factory=now)


class Preset(SQLModel, table=True):
    id: str = DBField(default_factory=uid, primary_key=True)
    name: str
    kind: str
    data_json: str = "{}"
    created_at: datetime = DBField(default_factory=now)


class VocalJob(SQLModel, table=True):
    """Persisted Vocal Lab render job (one active job at a time)."""

    id: str = DBField(default_factory=uid, primary_key=True)
    song_id: str = DBField(index=True)
    project_id: str
    status: str = "queued"
    progress: int = 0
    stage: str = "queued"
    voice: str
    request_json: str
    align_to_asset_id: str | None = None
    reference_asset_id: str | None = None
    consent_statement: str | None = None
    consent_recorded_at: datetime | None = None
    consent_reference_content_sha256: str | None = None
    reference_transcript: str | None = None
    reference_language: str | None = None
    backend: str = "mock"
    mock_clone_preview: bool = False
    asset_id: str | None = None
    error: str | None = None
    seed: int | None = None
    cancel_requested: bool = False
    created_at: datetime = DBField(default_factory=now)
    started_at: datetime | None = None
    completed_at: datetime | None = None


class SfxJob(SQLModel, table=True):
    """Persisted SFX render job (one active job at a time)."""

    id: str = DBField(default_factory=uid, primary_key=True)
    project_id: str = DBField(index=True)
    status: str = "queued"
    progress: int = 0
    stage: str = "queued"
    model_id: str
    prompt: str
    duration_s: float
    variants: int = 1
    backend: str = "mock"
    mock: bool = True
    request_json: str
    output_json: str | None = None
    error: str | None = None
    seed: int | None = None
    cancel_requested: bool = False
    created_at: datetime = DBField(default_factory=now)
    started_at: datetime | None = None
    completed_at: datetime | None = None


class TtsJob(SQLModel, table=True):
    """Persisted TTS narration job (one active job at a time)."""

    id: str = DBField(default_factory=uid, primary_key=True)
    project_id: str = DBField(index=True)
    status: str = "queued"
    progress: int = 0
    stage: str = "queued"
    model_id: str
    voice: str
    text: str
    speed: float = 1.0
    backend: str = "mock"
    mock: bool = True
    mock_speech: bool = True
    mock_clone_preview: bool = False
    reference_asset_id: str | None = None
    consent_statement: str | None = None
    consent_recorded_at: datetime | None = None
    request_json: str
    output_json: str | None = None
    error: str | None = None
    cancel_requested: bool = False
    created_at: datetime = DBField(default_factory=now)
    started_at: datetime | None = None
    completed_at: datetime | None = None


class VideoJob(SQLModel, table=True):
    """Persisted §20 video assembly job (one FFmpeg render at a time)."""

    id: str = DBField(default_factory=uid, primary_key=True)
    project_id: str = DBField(index=True)
    title: str
    status: str = "queued"
    progress: int = 0
    stage: str = "queued"
    stages_json: str = "[]"
    request_json: str
    ffmpeg_path: str | None = None
    ffmpeg_source: str | None = None
    output_json: str | None = None
    error: str | None = None
    cancel_requested: bool = False
    created_at: datetime = DBField(default_factory=now)
    started_at: datetime | None = None
    completed_at: datetime | None = None



class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commercial_mode: bool = True
    allow_noncommercial: bool = False
    enable_restricted_models: bool = False
    annual_revenue: float = Field(default=0, ge=0, allow_inf_nan=False)
    mau: int = Field(default=0, ge=0)
    country: str = ""


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    settings: Settings = Field(default_factory=Settings)


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    settings: Settings | None = None


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")
    duration_s: int = Field(default=30, ge=1, le=600)
    bpm: int | None = Field(default=None, ge=30, le=300)
    key: str | None = Field(default=None, max_length=100)
    seed: int | None = Field(default=None, ge=0, le=2147483647)
    variants: int = Field(default=1, ge=1, le=8)
    thinking: bool = False


class SongCreate(BaseModel):
    project_id: str
    title: str = Field(default="Untitled", min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=10000)
    lyrics: str | None = Field(default=None, max_length=50000)
    instrumental: bool = False
    model_id: str
    reference_asset_id: str | None = None
    params: Params = Field(default_factory=Params)


class SongPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    prompt: str | None = Field(default=None, min_length=1, max_length=10000)
    lyrics: str | None = Field(default=None, max_length=50000)
    instrumental: bool | None = None


class VersionCreate(BaseModel):
    params: Params = Field(default_factory=Params)


class RepaintCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_s: float = Field(ge=0)
    end_s: float
    prompt: str | None = Field(default=None, max_length=10000)
    source_asset_id: str | None = None


class ExtendCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    extra_s: int = Field(ge=1, le=600)
    prompt: str | None = Field(default=None, max_length=10000)


class CoverCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference_asset_id: str
    prompt: str | None = Field(default=None, max_length=10000)
    cover_strength: float = Field(default=1.0, ge=0.0, le=1.0)


class GenerationPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str | None = Field(default=None, max_length=200)
    favorite: bool | None = None


class ExportCreate(BaseModel):
    asset_id: str
    format: Literal["wav", "mp3", "flac", "mp4"] = "wav"


class PresetParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    duration_s: int | None = Field(default=None, ge=1, le=600)
    bpm: int | None = Field(default=None, ge=30, le=300)
    key: str | None = Field(default=None, max_length=100)
    seed: int | None = Field(default=None, ge=0, le=2147483647)
    variants: int | None = Field(default=None, ge=1, le=8)
    thinking: bool | None = None


class StylePresetData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1, max_length=10000)
    params: PresetParams = Field(default_factory=PresetParams)


class LyricsPresetData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lyrics: str = Field(max_length=50000)


class PersonaPresetData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str
    prompt: str = Field(min_length=1, max_length=10000)
    seed: int | None = Field(default=None, ge=0, le=2147483647)
    params: PresetParams = Field(default_factory=PresetParams)
    reference_asset_id: str | None = None


class PresetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["style", "persona", "lyrics"]
    data: dict[str, Any]


class PresetPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    data: dict[str, Any] | None = None


class LoraDatasetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    song_ids: list[str] = Field(min_length=8, max_length=20)
    custom_tag: str | None = Field(default=None, max_length=200)


class LoraTrainCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tensor_dir: str
    type: Literal["lora", "lokr"] = "lora"
    lora_rank: int | None = Field(default=None, ge=1, le=256)
    lora_alpha: int | None = Field(default=None, ge=1, le=512)
    lora_dropout: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    learning_rate: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    train_epochs: int | None = Field(default=None, ge=1)
    train_batch_size: int | None = Field(default=None, ge=1)
    gradient_accumulation: int | None = Field(default=None, ge=1)
    save_every_n_epochs: int | None = Field(default=None, ge=1)
    training_seed: int | None = None
    use_fp8: bool | None = None
    gradient_checkpointing: bool | None = None
    training_shift: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    output_dir: str | None = None


class LoraExportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lora_output_dir: str
    export_path: str | None = None


class StemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str
    model: Literal["htdemucs"] = "htdemucs"


class VocalReferenceConsent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: bool = False
    statement: str = Field(default="", max_length=2000)


class VocalReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1)
    consent: VocalReferenceConsent | None = None
    reference_transcript: str | None = Field(default=None, min_length=1, max_length=2000)
    reference_language: str = Field(default="en", min_length=2, max_length=16)


class VocalRenderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notes: list[VocalNote] = Field(min_length=1, max_length=512)
    bpm: int = Field(default=120, ge=30, le=300)
    time_signature: str = Field(default="4/4", min_length=3, max_length=16)
    voice: str = Field(default="mock-alto", min_length=1, max_length=64)
    align_to_asset_id: str | None = None
    vibrato: float = Field(default=0.0, ge=0.0, le=1.0)
    vibrato_rate: float = Field(default=5.5, ge=0.5, le=12.0)
    gain: float = Field(default=1.0, ge=0.0, le=2.0)
    seed: int | None = Field(default=None, ge=0, le=2147483647)
    per_note: list[VocalNoteOverride] | None = None
    reference: VocalReference | None = None
    reference_asset_id: str | None = None
    reference_transcript: str | None = Field(default=None, min_length=1, max_length=2000)
    reference_language: str = Field(default="en", min_length=2, max_length=16)

    @model_validator(mode="after")
    def validate_vocal_timeline(self) -> "VocalRenderCreate":
        max_end = 0.0
        for note in self.notes:
            if not math.isfinite(note.start_s) or not math.isfinite(note.duration_s):
                raise ValueError("note times must be finite")
            max_end = max(max_end, note.start_s + note.duration_s)
        if max_end > 600.0:
            raise ValueError("vocal timeline exceeds 600 seconds")
        return self


class SfxCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1, max_length=2000)
    duration_s: float = Field(default=10.0, ge=1.0, le=30.0)
    model_id: str = Field(min_length=1, max_length=200)
    seed: int | None = Field(default=None, ge=0, le=2147483647)
    variants: int = Field(default=1, ge=1, le=4)
    # SFX jobs are project-scoped for gating and the library. The default
    # dedicated library project is used when the client omits it (§18 keeps
    # the documented POST body unchanged).
    project_id: str | None = None
    steps: int | None = Field(default=None, ge=1, le=200)
    cfg_scale: float | None = Field(default=None, gt=0.0, le=20.0)
    backend: Literal["mock"] | None = None


class TtsCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=10000)
    voice: str = Field(min_length=1, max_length=64)
    project_id: str | None = None
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    model_id: str = Field(default=DEFAULT_TTS_MODEL_ID, min_length=1, max_length=200)
    # Explicit per-request mock preview selection (the §18-amendment pattern).
    # Other values are rejected by validation; "kokoro" is never an override.
    backend: Literal["mock"] | None = None


class TtsCloneConsent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: bool = False
    statement: str = Field(default="", max_length=2000)


class TtsCloneReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1)
    consent: TtsCloneConsent | None = None


class TtsClonePreviewCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: TtsCloneReference
    text: str = Field(min_length=1, max_length=10000)
    project_id: str | None = None
    backend: Literal["mock"] | None = None


class VideoComposeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=200)
    title: str = Field(default="Untitled video", min_length=1, max_length=200)
    image_asset_ids: list[str] = Field(default_factory=list, max_length=VIDEO_MAX_IMAGES)
    footage_asset_id: str | None = Field(default=None, min_length=1)
    narration_asset_ids: list[str] = Field(default_factory=list, max_length=100)
    music_asset_ids: list[str] = Field(default_factory=list, max_length=100)
    sfx_asset_ids: list[str] = Field(default_factory=list, max_length=100)
    duck_music: bool = True
    normalize_loudness: bool = True
    resolution: str = Field(default="1280x720", pattern=r"^\d{2,4}x\d{2,4}$")
    fps: int = Field(default=24, ge=1, le=60)
    image_duration_s: float = Field(default=5.0, ge=0.5, le=60.0, allow_inf_nan=False)

    @field_validator("resolution")
    @classmethod
    def validate_resolution(cls, value: str) -> str:
        width_text, height_text = value.casefold().split("x", 1)
        width, height = int(width_text), int(height_text)
        if width % 2 or height % 2:
            raise ValueError("resolution dimensions must be even for H.264")
        if width < 64 or height < 64 or width > 3840 or height > 2160:
            raise ValueError("resolution must be between 64x64 and 3840x2160")
        return f"{width}x{height}"


class AcceptLicense(BaseModel):
    license_hash: str = Field(pattern=r"^sha256:[0-9a-fA-F]{64}$")
    project_id: str
    confirmed: bool

    @model_validator(mode="after")
    def require_explicit_confirm(self) -> "AcceptLicense":
        if not self.confirmed:
            raise ValueError("confirmed must be true for explicit license acceptance")
        return self


class BackendSelect(BaseModel):
    model_config = ConfigDict(extra="forbid")
    music: Literal["mock", "acestep"]


def data_dir() -> Path:
    return Path(os.environ.get("OPENMUSIC_DATA_DIR", user_data_dir("OpenMusicStudio"))).resolve()


def acestep_workdir() -> Path | None:
    """Optional shared root with the ACE-Step server for LoRA dataset staging."""
    raw = (
        os.environ.get("OPENMUSIC_ACESTEP_WORKDIR")
        or os.environ.get("ACESTEP_WORKDIR")
        or ""
    ).strip()
    if not raw:
        return None
    root = Path(raw).expanduser().resolve()
    if not root.is_dir():
        raise HTTPException(422, f"OPENMUSIC_ACESTEP_WORKDIR is not a directory: {root}")
    return root


def lora_staging_root() -> Path:
    workdir = acestep_workdir()
    base = workdir if workdir is not None else data_dir()
    child = ".openmusic-lora" if workdir is not None else "lora"
    staging = (base / child).resolve()
    if not _is_strict_child(staging, base):
        raise HTTPException(404, "File not found")
    return staging


def repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def models_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass) / "models"
    return repo_root() / "models"


def web_dist_dir() -> Path:
    env = os.environ.get("OPENMUSIC_WEB_DIST")
    if env:
        return Path(env).resolve()
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "web"
        if bundled.is_dir():
            return bundled.resolve()
    return (repo_root() / "apps" / "web" / "dist").resolve()


def web_build_missing() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "error": {
                "code": "web_build_missing",
                "message": "Web UI build is not available",
                "details": None,
            }
        },
    )


def safe_web_path(dist: Path, relative: str) -> Path | None:
    if not relative or relative.startswith("/") or "\\" in relative:
        return None
    parts = relative.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    candidate = (dist / relative).resolve()
    if not candidate.is_relative_to(dist.resolve()):
        return None
    return candidate


def is_spa_deep_link(full_path: str) -> bool:
    """Client routes have no dotted segments; file-like paths must not fall through to index."""
    if not full_path or full_path == "api" or full_path.startswith("api/"):
        return False
    return all("." not in part for part in full_path.split("/") if part)


def registry() -> list[dict[str, Any]]:
    path = models_dir() / "registry.json"
    return json.loads(path.read_text(encoding="utf-8"))["models"]


def require_music_model(model_id: str) -> dict[str, Any]:
    model = find_model(model_id)
    if model.get("task", "music") != "music":
        raise HTTPException(
            422,
            f"Model '{model_id}' is a separation model, not a music generation model",
        )
    return model


def require_sfx_model(model_id: str) -> dict[str, Any]:
    model = find_model(model_id)
    if model.get("task") != "sfx":
        raise HTTPException(422, f"Model '{model_id}' is not an SFX model")
    return model


def require_tts_model(model_id: str) -> dict[str, Any]:
    try:
        model = find_model(model_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(422, f"Unknown TTS model '{model_id}'") from exc
        raise
    if model.get("task") != "tts":
        raise HTTPException(422, f"Model '{model_id}' is not a TTS model")
    return model


def find_model(model_id: str) -> dict[str, Any]:
    model = next((m for m in registry() if m["id"] == model_id), None)
    if model is None:
        raise HTTPException(404, "Model not found")
    return model


def snapshot_path(model: dict[str, Any]) -> Path:
    root = (models_dir() / "licenses").resolve()
    path = (models_dir() / model.get("license_snapshot", "")).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(404, "License snapshot unavailable")
    return path


_license_manifest_cache: dict[str, Any] | None = None


def licenses_manifest() -> dict[str, Any]:
    global _license_manifest_cache
    if _license_manifest_cache is not None:
        return _license_manifest_cache
    path = models_dir() / "licenses" / "licenses.json"
    if not path.is_file():
        _license_manifest_cache = {}
        return _license_manifest_cache
    try:
        _license_manifest_cache = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        _license_manifest_cache = {}
    return _license_manifest_cache


def manifest_entry(model_id: str) -> dict[str, Any] | None:
    for snap in licenses_manifest().get("snapshots", []):
        if snap.get("model_id") == model_id:
            return snap
    return None


def snapshot_digest(model: dict[str, Any]) -> str:
    path = snapshot_path(model)
    body = path.read_bytes().replace(b"\r\n", b"\n")
    return "sha256:" + hashlib.sha256(body).hexdigest()


def snapshot_incomplete(model: dict[str, Any]) -> bool:
    try:
        text = snapshot_path(model).read_text(encoding="utf-8")
        if "REPLACE WITH FULL LICENSE TEXT BEFORE SHIPPING" in text.upper():
            return True
    except (HTTPException, OSError, UnicodeError):
        return True
    entry = manifest_entry(model["id"])
    if entry is None or not entry.get("verified_complete"):
        return True
    recorded = str(entry.get("snapshot_sha256", "")).lower()
    if recorded != snapshot_digest(model).lower():
        return True
    return False


def license_acceptance_required(model: dict[str, Any]) -> bool:
    return not snapshot_incomplete(model)


def latest_license_acceptance(
    session: Session, model_id: str, project_id: str
) -> LicenseAcceptance | None:
    return session.exec(
        select(LicenseAcceptance)
        .where(LicenseAcceptance.model_id == model_id)
        .where(LicenseAcceptance.project_id == project_id)
        .order_by(LicenseAcceptance.accepted_at.desc(), LicenseAcceptance.id.desc())
    ).first()


def license_accepted(session: Session, model: dict[str, Any], project_id: str) -> bool:
    if not license_acceptance_required(model):
        return False
    record = latest_license_acceptance(session, model["id"], project_id)
    if record is None:
        return False
    return record.license_hash.lower() == snapshot_digest(model).lower()


UNVERIFIED_LICENSE_SNAPSHOT_MESSAGE = (
    "The archived license snapshot for this model is missing, incomplete, or tampered; "
    "real generation is blocked until a verified license snapshot is available"
)


def check_license_acceptance(session: Session, model: dict[str, Any], project_id: str) -> None:
    if music_backend() == "mock":
        return
    if snapshot_incomplete(model):
        raise HTTPException(409, UNVERIFIED_LICENSE_SNAPSHOT_MESSAGE)
    if not license_accepted(session, model, project_id):
        raise HTTPException(
            409,
            "Accept the current archived license snapshot before using this model",
        )


def check_model(model: dict[str, Any], settings: Settings) -> None:
    if model.get("tier") == "B" and not settings.enable_restricted_models:
        raise HTTPException(403, "Enable restricted models before selecting this model")
    if not model.get("commercial_ok", False) and (
        settings.commercial_mode or not settings.allow_noncommercial
    ):
        raise HTTPException(403, "Model is restricted to noncommercial use")
    for field, value in (("revenue_cap_usd", settings.annual_revenue), ("mau_cap", settings.mau)):
        cap = model.get(field)
        if settings.commercial_mode and cap is not None and value >= cap:
            raise HTTPException(403, f"Model license limit reached: {field}")
    if (
        settings.country.casefold()
        in {str(x).casefold() for x in model.get("territory_exclusions", [])}
        and settings.country
    ):
        raise HTTPException(403, "Model is unavailable in this territory")


_PRESET_DATA: dict[str, type[BaseModel]] = {
    "style": StylePresetData,
    "persona": PersonaPresetData,
    "lyrics": LyricsPresetData,
}


def validate_preset_data(kind: str, data: dict[str, Any]) -> str:
    """Validate one preset's data shape and return its canonical JSON."""
    try:
        parsed = _PRESET_DATA[kind].model_validate(data)
    except ValidationError as exc:
        raise HTTPException(422, f"Invalid {kind} preset data: {exc}") from exc
    if kind == "persona" and isinstance(parsed, PersonaPresetData):
        require_music_model(parsed.model_id)
    return parsed.model_dump_json(exclude_none=True)


def preset_json(row: Preset) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "kind": row.kind,
        "data": json.loads(row.data_json),
        "created_at": row.created_at,
    }


def project_json(p: Project) -> dict[str, Any]:
    return {**p.model_dump(exclude={"settings_json"}), "settings": json.loads(p.settings_json)}


def asset_json(a: Asset) -> dict[str, Any]:
    return {**a.model_dump(exclude={"metadata_json"}), "metadata": json.loads(a.metadata_json)}


def get_or_404(session: Session, cls: type, item_id: str) -> Any:
    obj = session.get(cls, item_id)
    if obj is None:
        raise HTTPException(404, f"{cls.__name__} not found")
    return obj


def safe_path(path: str) -> Path:
    candidate = Path(path).resolve()
    if not candidate.is_relative_to(data_dir()):
        raise HTTPException(404, "File not found")
    return candidate


def _is_strict_child(candidate: Path, root: Path) -> bool:
    resolved_root = root.resolve()
    return candidate != resolved_root and candidate.is_relative_to(resolved_root)


def safe_lora_path(path: str) -> Path:
    """Restrict LoRA tensor/output paths to strict children of data_dir() or lora_staging_root()."""
    raw = path.strip()
    if not raw:
        raise HTTPException(422, "Path cannot be empty")
    try:
        candidate = Path(raw).expanduser().resolve()
    except (OSError, ValueError) as exc:
        raise HTTPException(422, f"Invalid path: {exc}") from exc
    workdir = acestep_workdir()
    if _is_strict_child(candidate, data_dir()):
        return candidate
    if workdir is not None:
        staging = (workdir / ".openmusic-lora").resolve()
        if _is_strict_child(staging, workdir) and _is_strict_child(candidate, staging):
            return candidate
    raise HTTPException(404, "File not found")


def resolve_lora_export_path(export_path: str | None) -> Path:
    """Restrict LoRA export targets to strict children of data_dir()/lora/exports."""
    exports_root = (data_dir() / "lora" / "exports").resolve()
    if not _is_strict_child(exports_root, data_dir()):
        raise HTTPException(400, "export_path must be a directory inside lora/exports")
    exports_root.mkdir(parents=True, exist_ok=True)
    if export_path is None:
        return exports_root / uid()
    raw = export_path.strip()
    if not raw:
        raise HTTPException(400, "export_path must be a directory inside lora/exports")
    try:
        resolved = Path(raw).expanduser().resolve()
    except (OSError, ValueError) as exc:
        raise HTTPException(400, "export_path must be a directory inside lora/exports") from exc
    try:
        resolved.relative_to(exports_root)
    except ValueError as exc:
        raise HTTPException(400, "export_path must be a directory inside lora/exports") from exc
    if resolved == exports_root:
        raise HTTPException(400, "export_path cannot be the lora exports root itself")
    return resolved


_GENERATION_MIGRATIONS = (
    ("label", "ALTER TABLE generation ADD COLUMN label VARCHAR(200)"),
    (
        "favorite",
        "ALTER TABLE generation ADD COLUMN favorite BOOLEAN NOT NULL DEFAULT 0",
    ),
)


def migrate_generation_table(engine: Engine) -> None:
    """Add Phase 2 columns to legacy databases without touching existing rows."""
    with engine.begin() as conn:
        existing = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(generation)")}
        for column, statement in _GENERATION_MIGRATIONS:
            if column not in existing:
                conn.exec_driver_sql(statement)


_VOCALJOB_MIGRATIONS = (
    (
        "consent_reference_content_sha256",
        "ALTER TABLE vocaljob ADD COLUMN consent_reference_content_sha256 VARCHAR",
    ),
    (
        "reference_transcript",
        "ALTER TABLE vocaljob ADD COLUMN reference_transcript VARCHAR",
    ),
    (
        "reference_language",
        "ALTER TABLE vocaljob ADD COLUMN reference_language VARCHAR",
    ),
    (
        "backend",
        "ALTER TABLE vocaljob ADD COLUMN backend VARCHAR NOT NULL DEFAULT 'mock'",
    ),
)


def migrate_vocaljob_table(engine: Engine) -> None:
    """Add SoulX-era columns to legacy Phase 4 vocaljob tables without touching rows."""
    with engine.begin() as conn:
        rows = conn.exec_driver_sql("PRAGMA table_info(vocaljob)").fetchall()
        if not rows:
            return
        existing = {row[1] for row in rows}
        for column, statement in _VOCALJOB_MIGRATIONS:
            if column not in existing:
                conn.exec_driver_sql(statement)


_LICENSE_ACCEPTANCE_MIGRATIONS = (
    ("project_id", "ALTER TABLE licenseacceptance ADD COLUMN project_id VARCHAR"),
)


def migrate_licenseacceptance_table(engine: Engine) -> None:
    with engine.begin() as conn:
        rows = conn.exec_driver_sql("PRAGMA table_info(licenseacceptance)").fetchall()
        if not rows:
            return
        existing = {row[1] for row in rows}
        for column, statement in _LICENSE_ACCEPTANCE_MIGRATIONS:
            if column not in existing:
                conn.exec_driver_sql(statement)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _music_backend_override
    _music_backend_override = None
    data_dir().mkdir(parents=True, exist_ok=True)
    app.state.engine = create_engine(
        f"sqlite:///{(data_dir() / 'db.sqlite').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(app.state.engine)
    migrate_generation_table(app.state.engine)
    migrate_vocaljob_table(app.state.engine)
    migrate_licenseacceptance_table(app.state.engine)
    app.state.jobs = {}
    app.state.job_slot = asyncio.Semaphore(1)
    app.state.backend_lock = asyncio.Lock()
    app.state.stem_jobs = {}
    app.state.stem_tasks = {}
    app.state.stem_slot = asyncio.Semaphore(1)
    app.state.vocal_tasks = {}
    app.state.vocal_backends = {}
    app.state.vocal_slot = asyncio.Semaphore(1)
    app.state.sfx_tasks = {}
    app.state.sfx_backends = {}
    app.state.sfx_slot = asyncio.Semaphore(1)
    app.state.tts_tasks = {}
    app.state.tts_backends = {}
    app.state.tts_slot = asyncio.Semaphore(1)
    app.state.video_tasks = {}
    app.state.video_procs = {}
    app.state.video_slot = asyncio.Semaphore(1)
    with Session(app.state.engine) as session:
        for job in session.exec(
            select(Generation).where(Generation.status.in_(["queued", "running"]))
        ):
            job.status, job.stage, job.error, job.completed_at = (
                "failed",
                "failed",
                "Application stopped before generation completed",
                now(),
            )
            session.add(job)
        for vocal_job in session.exec(
            select(VocalJob).where(VocalJob.status.in_(["queued", "running"]))
        ):
            vocal_job.status, vocal_job.stage, vocal_job.completed_at = (
                "failed",
                "failed",
                now(),
            )
            vocal_job.error = "Application stopped before vocal render completed"
            session.add(vocal_job)
        for sfx_job in session.exec(
            select(SfxJob).where(SfxJob.status.in_(["queued", "running"]))
        ):
            sfx_job.status, sfx_job.stage, sfx_job.completed_at = (
                "failed",
                "failed",
                now(),
            )
            sfx_job.error = "Application stopped before SFX generation completed"
            session.add(sfx_job)
        for tts_job in session.exec(
            select(TtsJob).where(TtsJob.status.in_(["queued", "running"]))
        ):
            tts_job.status, tts_job.stage, tts_job.completed_at = (
                "failed",
                "failed",
                now(),
            )
            tts_job.error = "Application stopped before speech generation completed"
            session.add(tts_job)
        session.commit()
        for video_job in session.exec(
            select(VideoJob).where(VideoJob.status.in_(["queued", "running"]))
        ):
            video_job.status, video_job.stage, video_job.completed_at = (
                "failed",
                "failed",
                now(),
            )
            video_job.error = "Application stopped before video render completed"
            video_job.stages_json = json.dumps(["queued", "failed"])
            session.add(video_job)
        session.commit()
    for part_file in data_dir().glob("projects/*/songs/*/vocals/*.wav.part"):
        part_file.unlink(missing_ok=True)
    for part_file in data_dir().glob("projects/*/sfx/*/*.part"):
        part_file.unlink(missing_ok=True)
    for part_file in data_dir().glob("projects/*/tts/*/*.part"):
        part_file.unlink(missing_ok=True)
    for part_file in data_dir().glob("projects/*/video/**/*.part"):
        part_file.unlink(missing_ok=True)
    shutil.rmtree(data_dir() / "video" / "uploads", ignore_errors=True)
    yield
    jobs = list(app.state.jobs.values())
    for _, backend in jobs:
        await backend.cancel()
    await asyncio.gather(*(pair[0] for pair in jobs), return_exceptions=True)
    stem_tasks = list(app.state.stem_tasks.values())
    for task in stem_tasks:
        task.cancel()
    await asyncio.gather(*stem_tasks, return_exceptions=True)
    vocal_tasks = list(app.state.vocal_tasks.values())
    for backend in list(app.state.vocal_backends.values()):
        await backend.cancel()
    for task in vocal_tasks:
        task.cancel()
    await asyncio.gather(*vocal_tasks, return_exceptions=True)
    sfx_backends = list(app.state.sfx_backends.values())
    for backend in sfx_backends:
        await backend.cancel()
    sfx_tasks = list(app.state.sfx_tasks.values())
    for task in sfx_tasks:
        task.cancel()
    await asyncio.gather(*sfx_tasks, return_exceptions=True)
    tts_backends = list(app.state.tts_backends.values())
    for backend in tts_backends:
        await backend.cancel()
    tts_tasks = list(app.state.tts_tasks.values())
    for task in tts_tasks:
        task.cancel()
    await asyncio.gather(*tts_tasks, return_exceptions=True)
    video_tasks = list(app.state.video_tasks.values())
    for task in video_tasks:
        task.cancel()
    await asyncio.gather(*video_tasks, return_exceptions=True)
    for proc in list(app.state.video_procs.values()):
        await kill_ffmpeg_child(proc)
    app.state.engine.dispose()
    _music_backend_override = None


app = FastAPI(title="OpenMusic Studio", version="1.0.0", lifespan=lifespan)


def host_allowed(host_name: str, peer_host: str | None) -> bool:
    """Allow loopback Host, or legacy TestClient (Host testserver + peer testclient)."""
    if _is_loopback_hostname(host_name):
        return True
    return host_name.casefold() == "testserver" and peer_host == "testclient"


def request_host_allowed(request: Request) -> bool:
    host_header = request.headers.get("host")
    if not host_header:
        return False
    host_name, _ = _split_host_header(host_header)
    peer = request.client.host if request.client else None
    return host_allowed(host_name, peer)


@app.middleware("http")
async def reject_nonlocal_host(request: Request, call_next):
    if not request_host_allowed(request):
        return JSONResponse(
            status_code=403,
            content={
                "error": {
                    "code": "request_error",
                    "message": "Host is not allowed",
                    "details": None,
                }
            },
        )
    return await call_next(request)


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": "request_error", "message": str(exc.detail), "details": None}},
    )


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": {"code": "validation_error", "message": "Invalid request", "details": str(exc)}
        },
    )


def result_outputs(result: MusicResult) -> list[MusicResultVariant]:
    """Every output of a run, primary first; falls back to the primary fields."""
    if result.variants:
        return list(result.variants)
    return [
        MusicResultVariant(
            output_path=result.output_path,
            duration_s=result.duration_s,
            seed=result.seed,
            metadata=result.metadata,
        )
    ]


def discard_outputs(outputs: list[MusicResultVariant]) -> None:
    for output in outputs:
        Path(output.output_path).unlink(missing_ok=True)


async def run_job(job_id: str, backend: MusicBackend) -> None:
    engine = app.state.engine
    try:
        with Session(engine) as s:
            job = s.get(Generation, job_id)
            if not job or job.cancel_requested:
                return
            job.status, job.started_at = "running", now()
            s.add(job)
            s.commit()
            request = MusicRequest.model_validate_json(job.input_json)

        async def progress(value: int, stage: str) -> None:
            with Session(engine) as s:
                job = s.get(Generation, job_id)
                if not job or job.cancel_requested:
                    raise asyncio.CancelledError
                job.progress, job.stage = value, stage
                s.add(job)
                s.commit()

        result = await backend.generate(request, progress)
        outputs = result_outputs(result)
        with Session(engine) as s:
            job = s.get(Generation, job_id)
            if not job or job.cancel_requested:
                discard_outputs(outputs)
                return
            song = s.get(Song, job.song_id)
            if song is None:
                discard_outputs(outputs)
                return
            if request.task == "cover" and request.reference_asset_id:
                song.cover_asset_id = request.reference_asset_id
            assets: list[Asset] = []
            for index, output in enumerate(outputs):
                asset = Asset(
                    project_id=song.project_id,
                    song_id=song.id,
                    generation_id=job.id,
                    kind="audio",
                    path=output.output_path,
                    mime="audio/wav",
                    duration_s=output.duration_s,
                    metadata_json=json.dumps(
                        {
                            **output.metadata,
                            "seed": output.seed,
                            "model": song.model_id,
                            "backend": backend.name,
                            "variant": index,
                        }
                    ),
                )
                s.add(asset)
                assets.append(asset)
            primary = outputs[0]
            asset_ids = [asset.id for asset in assets]
            job.status, job.stage, job.progress = "succeeded", "done", 100
            job.seed, job.completed_at = primary.seed, now()
            job.output_json = json.dumps({"asset_id": asset_ids[0], "asset_ids": asset_ids})
            s.add(job)
            s.commit()
    except asyncio.CancelledError:
        with Session(engine) as s:
            job = s.get(Generation, job_id)
            if job:
                job.status, job.stage, job.completed_at = "cancelled", "cancelled", now()
                s.add(job)
                s.commit()
    except Exception as exc:
        with Session(engine) as s:
            job = s.get(Generation, job_id)
            if job:
                job.status, job.stage, job.error, job.completed_at = (
                    "failed",
                    "failed",
                    str(exc),
                    now(),
                )
                s.add(job)
                s.commit()
    finally:
        app.state.jobs.pop(job_id, None)


async def queued_job(job_id: str, backend: MusicBackend) -> None:
    """Run one generation at a time, keeping later jobs queued."""
    try:
        async with app.state.job_slot:
            await run_job(job_id, backend)
    finally:
        app.state.jobs.pop(job_id, None)


def gate_song(session: Session, song: Song) -> None:
    project = get_or_404(session, Project, song.project_id)
    model = find_model(song.model_id)
    settings = Settings.model_validate_json(project.settings_json)
    check_model(model, settings)
    check_license_acceptance(session, model, song.project_id)


def backend_model(song: Song, selected: str) -> str | None:
    return checkpoint_for(song.model_id) if selected == "acestep" else song.model_id


def start_generation(
    session: Session, song: Song, request: MusicRequest, selected: str
) -> Generation:
    """Create a queued generation and hand its single output path to a backend."""
    existing = session.exec(select(Generation).where(Generation.song_id == song.id)).all()
    job = Generation(
        song_id=song.id,
        version=max((g.version for g in existing), default=0) + 1,
        input_json=request.model_dump_json(),
        seed=request.seed,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    path = (
        data_dir()
        / "projects"
        / song.project_id
        / "songs"
        / song.id
        / "generations"
        / job.id
        / "output.wav"
    )
    backend = make_backend(path, selected=selected)
    task = asyncio.create_task(queued_job(job.id, backend))
    app.state.jobs[job.id] = (task, backend)
    return job


def enqueue(
    session: Session,
    song: Song,
    params: Params,
    selected: str,
    *,
    reference_asset_id: str | None = None,
) -> Generation:
    gate_song(session, song)
    reference_audio_path: str | None = None
    reference_id: str | None = None
    if reference_asset_id:
        reference = get_or_404(session, Asset, reference_asset_id)
        if reference.kind != "audio" or reference.project_id != song.project_id:
            raise HTTPException(422, "reference_asset_id must be an audio asset in this project")
        reference_audio_path = str(audio_asset_file(reference))
        reference_id = reference.id
    request = MusicRequest(
        prompt=song.prompt,
        lyrics=song.lyrics,
        duration_s=params.duration_s,
        task="instrumental" if song.instrumental else "text2music",
        bpm=params.bpm,
        key=params.key,
        seed=params.seed,
        variants=params.variants,
        model=backend_model(song, selected),
        thinking=params.thinking,
        reference_audio_path=reference_audio_path,
        reference_asset_id=reference_id,
    )
    return start_generation(session, song, request, selected)


def music_backend() -> str:
    if _music_backend_override is not None:
        selected = _music_backend_override
    else:
        selected = os.environ.get("OPENMUSIC_MUSIC_BACKEND", "mock").lower()
    if selected not in {"mock", "acestep"}:
        raise RuntimeError("OPENMUSIC_MUSIC_BACKEND must be mock or acestep")
    return selected


def _is_loopback_hostname(hostname: str) -> bool:
    name = hostname.strip().casefold().rstrip(".")
    if not name:
        return False
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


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


def assert_same_origin(request: Request) -> None:
    """Reject browser cross-origin / DNS-rebinding POSTs; allow no-Origin local clients."""
    origin = request.headers.get("origin")
    if not origin:
        return
    host_header = request.headers.get("host")
    if not host_header:
        raise HTTPException(403, "Cross-origin requests are not allowed")
    host_name, host_port = _split_host_header(host_header)
    if not _is_loopback_hostname(host_name):
        raise HTTPException(403, "Cross-origin requests are not allowed")
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(403, "Cross-origin requests are not allowed")
    if not _is_loopback_hostname(parsed.hostname):
        raise HTTPException(403, "Cross-origin requests are not allowed")
    req_scheme = request.url.scheme.casefold()
    try:
        origin_port = parsed.port if parsed.port is not None else _default_port(parsed.scheme)
    except ValueError as exc:
        raise HTTPException(403, "Cross-origin requests are not allowed") from exc
    effective_host_port = host_port if host_port is not None else _default_port(req_scheme)
    if (
        parsed.scheme.casefold() != req_scheme
        or parsed.hostname.casefold() != host_name.casefold()
        or origin_port != effective_host_port
    ):
        raise HTTPException(403, "Cross-origin requests are not allowed")


def checkpoint_for(model_id: str) -> str | None:
    checkpoints = {
        "ace-step-1.5": "acestep-v15-turbo",
        "ace-step-1.5-xl": "acestep-v15-xl-turbo",
    }
    if model_id not in checkpoints:
        raise HTTPException(409, "Only ACE-Step models are supported by the ACE-Step backend")
    return checkpoints[model_id]


def make_backend(path: Path, selected: str | None = None) -> MusicBackend:
    name = selected if selected is not None else music_backend()
    if name not in {"mock", "acestep"}:
        raise RuntimeError("OPENMUSIC_MUSIC_BACKEND must be mock or acestep")
    if name == "mock":
        return MockBackend(path)
    return AcestepBackend(path, os.environ.get("ACESTEP_API_URL", "http://127.0.0.1:8001"))


class LoraUpstreamError(RuntimeError):
    """ACE-Step rejection that keeps the upstream HTTP status for honest mapping."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class LoraProxy:
    """Bounded loopback proxy for the ACE-Step dataset and training endpoints."""

    def __init__(
        self, base_url: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.base_url = _local_url(base_url)
        self.transport = transport
        self.health_data: dict[str, Any] = {}

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            transport=self.transport,
            timeout=30,
            follow_redirects=False,
            trust_env=False,
        )

    async def is_available(self) -> bool:
        try:
            async with self._client() as client:
                response = await client.get("/health", timeout=3.0)
                response.raise_for_status()
                body = response.json()
                data = body.get("data")
                if not isinstance(data, dict):
                    return False
                self.health_data = data
                return body.get("code", 200) == 200 and data.get("status") == "ok"
        except (httpx.HTTPError, ValueError, AttributeError):
            return False

    async def _data(self, response: httpx.Response) -> dict[str, Any]:
        if not response.is_success:
            raise LoraUpstreamError(str(_http_error(response)), response.status_code)
        try:
            body = response.json()
        except ValueError as exc:
            raise LoraUpstreamError("ACE-Step returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise LoraUpstreamError("ACE-Step returned an invalid response")
        if body.get("code", 200) != 200 or body.get("error"):
            detail = body.get("error")
            if isinstance(detail, dict):
                detail = detail.get("message") or json.dumps(detail)
            raise LoraUpstreamError(f"ACE-Step returned an error: {detail or 'invalid response'}")
        data = body.get("data")
        if not isinstance(data, dict):
            raise LoraUpstreamError("ACE-Step returned an invalid response payload")
        return data

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        try:
            async with self._client() as client:
                kwargs: dict[str, Any] = {}
                if timeout is not None:
                    kwargs["timeout"] = timeout
                if method == "GET":
                    response = await client.get(path, **kwargs)
                else:
                    response = await client.post(path, json=payload, **kwargs)
        except httpx.HTTPError as exc:
            raise LoraUpstreamError(
                f"ACE-Step is unavailable or returned an HTTP error at {self.base_url}: {exc}"
            ) from exc
        return await self._data(response)

    async def init_models(self) -> dict[str, Any]:
        return await self._request("POST", "/v1/init", {"init_llm": False}, timeout=120.0)

    async def dataset_scan(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/v1/dataset/scan", payload)

    async def dataset_save(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/v1/dataset/save", payload)

    async def dataset_preprocess_async(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/v1/dataset/preprocess_async", payload)

    async def preprocess_status(self, task_id: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/v1/dataset/preprocess_status/{quote(task_id, safe='')}"
        )

    async def training_start(self, payload: dict[str, Any], *, lokr: bool) -> dict[str, Any]:
        path = "/v1/training/start_lokr" if lokr else "/v1/training/start"
        return await self._request("POST", path, payload, timeout=60.0)

    async def training_status(self) -> dict[str, Any]:
        return await self._request("GET", "/v1/training/status")

    async def training_stop(self) -> dict[str, Any]:
        return await self._request("POST", "/v1/training/stop", {})

    async def training_export(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/v1/training/export", payload, timeout=60.0)


def lora_proxy() -> LoraProxy:
    return LoraProxy(os.environ.get("ACESTEP_API_URL", "http://127.0.0.1:8001"))


async def lora_or_409() -> LoraProxy:
    if music_backend() != "acestep":
        raise HTTPException(409, LORA_UNAVAILABLE_MESSAGE)
    try:
        proxy = lora_proxy()
    except ValueError:
        raise HTTPException(409, LORA_UNAVAILABLE_MESSAGE) from None
    if not await proxy.is_available():
        raise HTTPException(409, LORA_UNAVAILABLE_MESSAGE)
    return proxy


def lora_loaded_model_rejection(loaded_model: Any) -> str | None:
    """Reject built-in trainer starts when ACE-Step has a non-turbo checkpoint loaded."""
    if not isinstance(loaded_model, str) or not loaded_model.strip():
        return None
    normalized = loaded_model.casefold()
    if any(token in normalized for token in ("xl", "base", "sft")):
        return LORA_TURBO_ONLY_MESSAGE
    if "turbo" not in normalized:
        return LORA_TURBO_ONLY_MESSAGE
    return None


def enrich_lora_training_status(data: dict[str, Any]) -> dict[str, Any]:
    """Append actionable OpenMusic guidance to OOM/quantization LoRA failures.

    Upstream ``error`` text is preserved verbatim (fail-closed): OpenMusic never
    replaces it, only *appends* its own guidance when ``status`` or ``error``
    mentions an out-of-memory or non-quantized/quantization failure. Normal
    progress statuses are returned unchanged.
    """
    status_text = str(data.get("status") or "").casefold()
    upstream_error = data.get("error")
    error_text = upstream_error if isinstance(upstream_error, str) else ""
    signal = f"{status_text} {error_text}".casefold()

    if "non-quantized" in signal or "quantization" in signal:
        guidance = LORA_QUANTIZATION_STATUS_ERROR
    elif "cuda out of memory" in signal or "out of memory" in signal:
        guidance = LORA_OOM_STATUS_ERROR
    else:
        return data

    # A structured (non-text) upstream error cannot be appended to without
    # corrupting it, so leave it untouched rather than dropping it.
    if upstream_error and not isinstance(upstream_error, str):
        return data
    # Re-enriching an already-enriched payload must be a no-op: the guidance
    # text itself contains the trigger keywords, so guard against double append.
    if guidance in error_text:
        return data

    enriched = dict(data)
    enriched["error"] = f"{error_text} {guidance}" if error_text else guidance
    return enriched


def _is_safe_root_detail(detail: str) -> bool:
    normalized = detail.casefold()
    return any(
        token in normalized
        for token in (
            "rejected unsafe",
            "unsafe directory",
            "safe root",
            "escapes safe root",
        )
    )


def _is_safe_root_error(exc: LoraUpstreamError) -> bool:
    return _is_safe_root_detail(str(exc))


async def proxy_data(
    call: Awaitable[dict[str, Any]], *, map_safe_root: bool = False
) -> dict[str, Any]:
    """Await an upstream call, preserving 404s and optionally mapping safe-root rejections."""
    try:
        return await call
    except LoraUpstreamError as exc:
        if map_safe_root and _is_safe_root_error(exc):
            raise HTTPException(409, ACESTEP_WORKDIR_CONFLICT_MESSAGE) from exc
        status = 404 if exc.status_code == 404 else 502
        raise HTTPException(status, str(exc)) from exc


def ffmpeg_detection() -> tuple[str | None, str]:
    """Return (executable, detection source) without ever bundling or downloading."""
    override = os.environ.get("OPENMUSIC_FFMPEG_PATH")
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate), "OPENMUSIC_FFMPEG_PATH"
        return None, "OPENMUSIC_FFMPEG_PATH"
    return shutil.which("ffmpeg"), "PATH"


def ffmpeg_executable() -> str | None:
    return ffmpeg_detection()[0]


def require_video_ffmpeg() -> tuple[str, str]:
    executable, source = ffmpeg_detection()
    if executable is None:
        raise HTTPException(409, FFMPEG_MISSING_MESSAGE)
    return executable, source


def ffmpeg_command(executable: str, args: list[str]) -> list[str]:
    """Build the process argv; Windows batch wrappers run through cmd.exe."""
    if os.name == "nt" and Path(executable).suffix.casefold() in {".bat", ".cmd"}:
        command = subprocess.list2cmdline([executable, *args])
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command]
    return [executable, *args]


def run_ffmpeg(executable: str, source: Path, target: Path, fmt: str) -> None:
    args = ["-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source), "-vn"]
    if fmt == "mp3":
        args.extend(["-codec:a", "libmp3lame", "-q:a", "2"])
    else:
        args.extend(["-codec:a", "flac"])
    args.append(str(target))
    try:
        completed = subprocess.run(
            ffmpeg_command(executable, args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        target.unlink(missing_ok=True)
        raise HTTPException(500, f"FFmpeg export failed: {exc}") from exc
    if completed.returncode != 0:
        target.unlink(missing_ok=True)
        detail = (completed.stderr or completed.stdout).strip()[-500:]
        raise HTTPException(
            500,
            f"FFmpeg export failed (exit {completed.returncode}): {detail or 'no error output'}",
        )
    if not target.is_file() or target.stat().st_size == 0:
        target.unlink(missing_ok=True)
        raise HTTPException(500, "FFmpeg did not produce the exported file")


def wav_duration(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as audio:
            rate = audio.getframerate()
            return audio.getnframes() / rate if rate else None
    except (OSError, EOFError, wave.Error):
        return None


def make_stem_backend() -> StemBackend:
    return DemucsStemBackend()


def stem_job_json(job: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": job["status"],
        "progress": job["progress"],
        "stage": job["stage"],
        "stems": job["stems"],
    }
    if job.get("error"):
        payload["error"] = job["error"]
    return payload


def checked_stem_outputs(stems: list[tuple[str, Path]]) -> list[tuple[str, Path]]:
    """Require exactly the four documented stems, each inside the data directory."""
    found: dict[str, Path] = {}
    for name, path in stems:
        if name not in STEM_NAMES:
            raise RuntimeError(f"Stem backend returned an unknown stem '{name}'")
        if name in found:
            raise RuntimeError(f"Stem backend returned the '{name}' stem twice")
        candidate = Path(path).resolve()
        if not candidate.is_relative_to(data_dir()) or not candidate.is_file():
            raise RuntimeError(f"Stem backend did not write the '{name}' output")
        found[name] = candidate
    missing = [name for name in STEM_NAMES if name not in found]
    if missing:
        raise RuntimeError(f"Stem backend did not produce: {', '.join(missing)}")
    return [(name, found[name]) for name in STEM_NAMES]


def discard_stem_dir(out_dir: Path) -> None:
    root = out_dir.resolve()
    if not root.is_relative_to(data_dir()) or root == data_dir():
        return
    shutil.rmtree(root, ignore_errors=True)
    try:
        root.parent.rmdir()
    except OSError:
        pass


async def run_stem_job(job_id: str, out_dir: Path, backend: StemBackend) -> None:
    job = app.state.stem_jobs[job_id]
    engine = app.state.engine
    job.update(status="running", progress=0, stage="separating")

    async def progress(value: int, stage: str) -> None:
        job.update(progress=max(0, min(99, value)), stage=stage)

    try:
        with Session(engine) as s:
            asset = s.get(Asset, job["asset_id"])
            song = s.get(Song, asset.song_id) if asset is not None else None
            if asset is None or song is None:
                raise RuntimeError("Source audio was deleted before separation finished")
            source = safe_path(asset.path)
        if not source.is_file():
            raise RuntimeError("Source audio file is missing")
        stems = checked_stem_outputs(await backend.separate(source, out_dir, progress))
        with Session(engine) as s:
            asset = s.get(Asset, job["asset_id"])
            if asset is None:
                raise RuntimeError("Source audio was deleted before separation finished")
            created: list[Asset] = []
            for name, path in stems:
                record = Asset(
                    project_id=asset.project_id,
                    song_id=asset.song_id,
                    generation_id=asset.generation_id,
                    kind="stem",
                    path=str(path),
                    mime="audio/wav",
                    duration_s=wav_duration(path),
                    metadata_json=json.dumps(
                        {
                            "stem": name,
                            "model": STEM_MODEL_ID,
                            "backend": backend.name,
                            "source_asset_id": asset.id,
                        }
                    ),
                )
                s.add(record)
                created.append(record)
            s.commit()
            records = [
                {"name": name, "asset_id": record.id}
                for (name, _), record in zip(stems, created, strict=True)
            ]
        job.update(status="succeeded", progress=100, stage="done", stems=records)
    except asyncio.CancelledError:
        discard_stem_dir(out_dir)
        job.update(status="failed", stage="failed", error="Stem separation was cancelled")
        raise
    except Exception as exc:
        discard_stem_dir(out_dir)
        job.update(status="failed", stage="failed", error=str(exc), stems=[])


async def queued_stem_job(job_id: str, out_dir: Path, backend: StemBackend) -> None:
    """Run one stems job at a time, keeping later jobs queued."""
    try:
        async with app.state.stem_slot:
            await run_stem_job(job_id, out_dir, backend)
    finally:
        app.state.stem_tasks.pop(job_id, None)


SOULX_VOICE_PRESET: dict[str, Any] = {
    "id": SOULX_VOICE_ID,
    "name": "Your dry reference (SoulX-Singer)",
    "kind": "reference",
    "experimental": True,
    "description": (
        "Local SoulX-Singer singing synthesis from your consented dry vocal WAV and "
        "matching transcript. Requires the optional SoulX loopback service — not a "
        "shipped preset voice."
    ),
    "range_midi": [21, 108],
    "default_pitch_hz": 440.0,
    "requires_reference": True,
    "requires_transcript": True,
}

SOULX_VOCAL_GATE_BLOCK_REASON = (
    "SoulX-Singer singing synthesis is blocked until SoulX-Singer has a verified "
    "model-registry entry and complete license gate in OpenMusic Studio. Use a mock "
    "vocal voice for previews now; real SoulX rendering will unlock after registry "
    "and licensing integration lands."
)


def soulx_vocal_gate_block_reason() -> str | None:
    """Fail-closed stopgap while SoulX lacks registry and license-gate integration."""
    return SOULX_VOCAL_GATE_BLOCK_REASON


def assert_soulx_vocal_allowed() -> None:
    reason = soulx_vocal_gate_block_reason()
    if reason is not None:
        raise HTTPException(409, reason)


def make_vocal_backend() -> MockVocalBackend:
    return MockVocalBackend()


def _soulx_loopback_request_headers(
    request: Request | None,
) -> tuple[str | None, str | None, str]:
    """Bind SoulX adapter same-origin checks only for real loopback browser requests."""
    if request is None:
        return None, None, "http"
    from openmusic.backends.vocal_soulx import _is_loopback_host, _split_host_header

    host = request.headers.get("host")
    origin = request.headers.get("origin")
    scheme = str(request.url.scheme)
    if host:
        host_name, _ = _split_host_header(host)
        if not _is_loopback_host(host_name):
            return None, None, scheme
    if origin:
        parsed = urlsplit(origin)
        if not parsed.hostname or not _is_loopback_host(parsed.hostname):
            origin = None
    return origin, host, scheme


def build_soulx_vocal_backend(
    *,
    reference_audio_path: str,
    reference_transcript: str,
    reference_language: str,
    consent: SoulxConsent,
    allowed_root: Path,
    request: Request | None = None,
    transport: Any = None,
) -> SoulxVocalBackend:
    origin, host, scheme = _soulx_loopback_request_headers(request)
    return SoulxVocalBackend(
        soulx_url(),
        reference_audio_path=reference_audio_path,
        reference_transcript=reference_transcript,
        reference_language=reference_language,
        consent=consent,
        allowed_root=allowed_root,
        request_origin=origin,
        request_host=host,
        request_scheme=scheme,
        transport=transport,
    )


def soulx_vocal_health_hint(health: SoulxHealth) -> str:
    if health.status == "loading":
        return SOULX_LOADING_HINT
    if health.detail:
        return health.detail
    return SOULX_INSTALL_HINT


async def probe_soulx_vocal_service() -> SoulxHealth:
    backend = SoulxVocalBackend(soulx_url())
    return await backend.service_health()


def vocal_job_json(job: VocalJob) -> dict[str, Any]:
    mock_vocal = job.backend != "soulx"
    return {
        "job_id": job.id,
        "song_id": job.song_id,
        "status": job.status,
        "progress": job.progress,
        "stage": job.stage,
        "asset_id": job.asset_id,
        "error": job.error,
        "experimental": True,
        "backend": job.backend,
        "mock_vocal": mock_vocal,
        "mock_clone_preview": job.mock_clone_preview,
        "voice": job.voice,
        "align_to_asset_id": job.align_to_asset_id,
        "reference_asset_id": job.reference_asset_id,
        "reference_transcript": job.reference_transcript,
        "consent_recorded_at": (
            job.consent_recorded_at.isoformat() if job.consent_recorded_at else None
        ),
        "seed": job.seed,
        "created_at": job.created_at,
        "completed_at": job.completed_at,
    }


def vocal_generation_for(session: Session, song_id: str) -> Generation | None:
    """Newest succeeded generation, else the latest generation for the song."""
    generation = session.exec(
        select(Generation)
        .where(Generation.song_id == song_id, Generation.status == "succeeded")
        .order_by(Generation.created_at.desc())
    ).first()
    if generation is not None:
        return generation
    return session.exec(
        select(Generation)
        .where(Generation.song_id == song_id)
        .order_by(Generation.created_at.desc())
    ).first()


async def stop_vocal_job(job_id: str) -> None:
    backend = app.state.vocal_backends.get(job_id)
    if backend is not None:
        await backend.cancel()
    task = app.state.vocal_tasks.get(job_id)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def run_vocal_job(
    job_id: str,
    output_path: Path,
    backend: MockVocalBackend | SoulxVocalBackend,
) -> None:
    engine = app.state.engine
    with Session(engine) as session:
        job = session.get(VocalJob, job_id)
        if job is None:
            return
        if job.cancel_requested:
            job.status, job.stage, job.completed_at = "cancelled", "cancelled", now()
            session.add(job)
            session.commit()
            return
        job.status, job.stage, job.progress = "running", "synthesizing", 0
        job.started_at = now()
        session.add(job)
        session.commit()

    try:
        with Session(engine) as session:
            job = session.get(VocalJob, job_id)
            if job is None:
                return
            request = VocalRequest.model_validate_json(job.request_json)

        if job.backend == "soulx":
            gate_reason = soulx_vocal_gate_block_reason()
            if gate_reason is not None:
                raise RuntimeError(gate_reason)
            if job.reference_asset_id != request.reference_asset_id:
                raise RuntimeError(
                    "Reference asset does not match the asset covered by recorded consent"
                )
            if (
                job.consent_reference_content_sha256
                and request.reference_audio_path
            ):
                ref_path = Path(request.reference_audio_path)
                if not ref_path.is_file():
                    raise RuntimeError("Consented reference audio file is missing")
                current_hash = asset_content_sha256(ref_path)
                if current_hash != job.consent_reference_content_sha256:
                    raise RuntimeError(
                        "Reference audio content changed since consent was recorded "
                        "for this specific asset"
                    )

        async def progress(value: int, stage: str) -> None:
            with Session(engine) as session:
                job = session.get(VocalJob, job_id)
                if job is None or job.cancel_requested:
                    raise asyncio.CancelledError
                job.progress, job.stage = max(0, min(99, value)), stage
                session.add(job)
                session.commit()

        result = await backend.synthesize(request, str(output_path), progress)
        with Session(engine) as session:
            job = session.get(VocalJob, job_id)
            if job is None or job.cancel_requested:
                Path(output_path).unlink(missing_ok=True)
                if job is not None:
                    job.status, job.stage, job.completed_at = "cancelled", "cancelled", now()
                    session.add(job)
                    session.commit()
                return
            song = session.get(Song, job.song_id)
            if song is None:
                raise RuntimeError("Song was deleted before the vocal render finished")
            if not Path(result.output_path).is_file():
                raise RuntimeError("Vocal backend did not write its WAV output")
            result_path = Path(result.output_path).resolve()
            if not result_path.is_relative_to(data_dir()):
                raise RuntimeError("Vocal backend wrote outside the OpenMusic data directory")
            generation = vocal_generation_for(session, song.id)
            effective_seed = result.metadata.get("seed")
            if isinstance(effective_seed, int):
                job.seed = effective_seed
            mock_vocal = result.metadata.get("mock_vocal")
            if not isinstance(mock_vocal, bool):
                mock_vocal = job.backend != "soulx"
            metadata = {
                **result.metadata,
                "experimental": True,
                "mock_vocal": mock_vocal,
                "mock_clone_preview": job.mock_clone_preview if mock_vocal else False,
                "voice": request.voice,
                "bpm": request.bpm,
                "time_signature": request.time_signature,
                "notes_count": len(request.notes),
                "align_to_asset_id": job.align_to_asset_id,
                "reference_asset_id": job.reference_asset_id,
                "reference_transcript": job.reference_transcript,
                "consent_reference_content_sha256": job.consent_reference_content_sha256,
                "seed": job.seed if job.seed is not None else effective_seed,
                "backend": backend.name,
            }
            asset = Asset(
                project_id=song.project_id,
                song_id=song.id,
                generation_id=generation.id if generation is not None else None,
                kind="vocal",
                path=str(result_path),
                mime="audio/wav",
                duration_s=result.duration_s,
                metadata_json=json.dumps(metadata),
            )
            session.add(asset)
            job.asset_id, job.status, job.progress, job.stage = (
                asset.id,
                "succeeded",
                100,
                "done",
            )
            job.completed_at = now()
            session.add(job)
            session.commit()
    except asyncio.CancelledError:
        Path(output_path).unlink(missing_ok=True)
        with Session(engine) as session:
            job = session.get(VocalJob, job_id)
            if job is not None and job.status != "succeeded":
                job.status, job.stage, job.completed_at = "cancelled", "cancelled", now()
                job.error = "Vocal render was cancelled"
                session.add(job)
                session.commit()
        raise
    except Exception as exc:
        Path(output_path).unlink(missing_ok=True)
        with Session(engine) as session:
            job = session.get(VocalJob, job_id)
            if job is not None and job.status not in ("succeeded", "cancelled"):
                job.status, job.stage, job.error, job.completed_at = (
                    "failed",
                    "failed",
                    str(exc),
                    now(),
                )
                session.add(job)
                session.commit()
    finally:
        app.state.vocal_tasks.pop(job_id, None)
        app.state.vocal_backends.pop(job_id, None)


async def queued_vocal_job(
    job_id: str, output_path: Path, backend: MockVocalBackend | SoulxVocalBackend
) -> None:
    try:
        async with app.state.vocal_slot:
            await run_vocal_job(job_id, output_path, backend)
    finally:
        app.state.vocal_tasks.pop(job_id, None)


def sfx_backend_name() -> str:
    selected = os.environ.get("OPENMUSIC_SFX_BACKEND", "mock").strip().lower()
    if selected not in {"mock", "moss"}:
        raise RuntimeError(SFX_BACKEND_SELECTION_ERROR)
    return selected


def make_sfx_backend(selected: str, output_path: Path) -> SfxBackend:
    if selected == "mock":
        return MockSfxBackend(output_path)
    if selected == "moss":
        return MossSfxBackend(output_path, moss_sfx_url())
    raise RuntimeError(SFX_BACKEND_SELECTION_ERROR)


async def moss_sfx_available() -> bool:
    """Probe the optional MOSS loopback service without ever creating a job."""
    try:
        backend = make_sfx_backend("moss", data_dir() / "sfx-health-probe.wav")
        return await backend.is_available()
    except (RuntimeError, ValueError):
        return False


def sfx_project_for(session: Session, project_id: str | None) -> Project:
    """Resolve the SFX job's project; §18 bodies may omit it (dedicated library)."""
    if project_id is not None:
        return get_or_404(session, Project, project_id)
    project = session.get(Project, SFX_LIBRARY_PROJECT_ID)
    if project is None:
        project = Project(
            id=SFX_LIBRARY_PROJECT_ID,
            name=SFX_LIBRARY_PROJECT_NAME,
            settings_json=Settings().model_dump_json(),
        )
        session.add(project)
        session.commit()
        session.refresh(project)
    return project


def sfx_job_asset_ids(job: SfxJob) -> list[str]:
    if not job.output_json:
        return []
    try:
        data = json.loads(job.output_json)
    except ValueError:
        return []
    ids = data.get("asset_ids") if isinstance(data, dict) else None
    if isinstance(ids, list):
        return [value for value in ids if isinstance(value, str)]
    asset_id = data.get("asset_id") if isinstance(data, dict) else None
    return [asset_id] if isinstance(asset_id, str) else []


def sfx_job_json(job: SfxJob) -> dict[str, Any]:
    asset_ids = sfx_job_asset_ids(job)
    return {
        "job_id": job.id,
        "project_id": job.project_id,
        "status": job.status,
        "progress": job.progress,
        "stage": job.stage,
        "asset_id": asset_ids[0] if asset_ids else None,
        "asset_ids": asset_ids,
        "error": job.error,
        "model": job.model_id,
        "backend": job.backend,
        "mock": job.mock,
        "mock_sfx": job.mock,
        "prompt": job.prompt,
        "duration_s": job.duration_s,
        "seed": job.seed,
        "variants": job.variants,
        "created_at": job.created_at,
        "completed_at": job.completed_at,
    }


def sfx_result_outputs(result: SfxResult) -> list[SfxResultVariant]:
    if result.variants:
        return list(result.variants)
    return [
        SfxResultVariant(
            output_path=result.output_path,
            duration_s=result.duration_s,
            seed=result.seed,
            metadata=result.metadata,
        )
    ]


def discard_sfx_outputs(base: Path, count: int) -> None:
    for path in variant_paths(base, max(1, count)):
        path.unlink(missing_ok=True)
        path.with_name(f"{path.name}.part").unlink(missing_ok=True)


async def run_sfx_job(job_id: str, output_path: Path, backend: SfxBackend) -> None:
    engine = app.state.engine
    with Session(engine) as session:
        job = session.get(SfxJob, job_id)
        if job is None:
            return
        if job.cancel_requested:
            job.status, job.stage, job.completed_at = "cancelled", "cancelled", now()
            session.add(job)
            session.commit()
            return
        job.status, job.stage, job.progress = "running", "rendering", 0
        job.started_at = now()
        session.add(job)
        session.commit()
    variants = 1
    try:
        with Session(engine) as session:
            job = session.get(SfxJob, job_id)
            if job is None:
                return
            request = SfxRequest.model_validate_json(job.request_json)
            variants = job.variants

        async def progress(value: int, stage: str) -> None:
            with Session(engine) as session:
                job = session.get(SfxJob, job_id)
                if job is None or job.cancel_requested:
                    raise asyncio.CancelledError
                job.progress, job.stage = max(0, min(99, value)), stage
                session.add(job)
                session.commit()

        result = await backend.generate(request, progress)
        outputs = sfx_result_outputs(result)
        if len(outputs) != variants:
            raise RuntimeError(
                f"SFX backend returned {len(outputs)} output(s) for "
                f"{variants} requested variant(s)"
            )
        with Session(engine) as session:
            job = session.get(SfxJob, job_id)
            if job is None or job.cancel_requested:
                discard_sfx_outputs(output_path, variants)
                if job is not None:
                    job.status, job.stage, job.completed_at = (
                        "cancelled",
                        "cancelled",
                        now(),
                    )
                    session.add(job)
                    session.commit()
                return
            project = session.get(Project, job.project_id)
            if project is None:
                raise RuntimeError("Project was deleted before SFX generation finished")
            is_mock = backend.name == "mock"
            assets: list[Asset] = []
            for index, output in enumerate(outputs):
                path = Path(output.output_path).resolve()
                if not path.is_relative_to(data_dir()) or not path.is_file():
                    raise RuntimeError("SFX backend did not write a valid output file")
                duration = wav_duration(path)
                if duration is None:
                    raise RuntimeError("SFX backend wrote an invalid WAV file")
                metadata = {
                    **output.metadata,
                    "backend": backend.name,
                    "mock_sfx": is_mock,
                    "mock": is_mock,
                    "prompt": request.prompt,
                    "duration_s": duration,
                    "seed": output.seed,
                    "model": job.model_id,
                    "variants": len(outputs),
                    "variant": index,
                }
                if output.seed != request.seed and request.seed is not None:
                    metadata["requested_seed"] = request.seed
                asset = Asset(
                    project_id=job.project_id,
                    song_id=None,
                    generation_id=None,
                    kind="sfx",
                    path=str(path),
                    mime="audio/wav",
                    duration_s=duration,
                    metadata_json=json.dumps(metadata),
                )
                session.add(asset)
                assets.append(asset)
            session.flush()
            asset_ids = [asset.id for asset in assets]
            primary = outputs[0]
            job.seed = primary.seed if primary.seed is not None else request.seed
            job.status, job.stage, job.progress = "succeeded", "done", 100
            job.completed_at = now()
            job.output_json = json.dumps(
                {"asset_id": asset_ids[0], "asset_ids": asset_ids}
            )
            session.add(job)
            session.commit()
    except asyncio.CancelledError:
        discard_sfx_outputs(output_path, variants)
        with Session(engine) as session:
            job = session.get(SfxJob, job_id)
            if job is not None and job.status != "succeeded":
                job.status, job.stage, job.completed_at = (
                    "cancelled",
                    "cancelled",
                    now(),
                )
                job.error = "SFX generation was cancelled"
                session.add(job)
                session.commit()
        raise
    except Exception as exc:
        discard_sfx_outputs(output_path, variants)
        with Session(engine) as session:
            job = session.get(SfxJob, job_id)
            if job is not None and job.status not in ("succeeded", "cancelled"):
                job.status, job.stage, job.error, job.completed_at = (
                    "failed",
                    "failed",
                    str(exc),
                    now(),
                )
                session.add(job)
                session.commit()
    finally:
        app.state.sfx_tasks.pop(job_id, None)
        app.state.sfx_backends.pop(job_id, None)


async def queued_sfx_job(job_id: str, output_path: Path, backend: SfxBackend) -> None:
    """Run one SFX render at a time, keeping later jobs queued."""
    try:
        async with app.state.sfx_slot:
            await run_sfx_job(job_id, output_path, backend)
    finally:
        app.state.sfx_tasks.pop(job_id, None)


async def stop_sfx_job(job_id: str) -> None:
    backend = app.state.sfx_backends.get(job_id)
    if backend is not None:
        await backend.cancel()
    task = app.state.sfx_tasks.get(job_id)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def tts_backend_name() -> str:
    selected = os.environ.get("OPENMUSIC_TTS_BACKEND", "kokoro").strip().lower()
    if selected not in {"kokoro", "mock"}:
        raise RuntimeError(TTS_BACKEND_SELECTION_ERROR)
    return selected


def make_tts_backend(selected: str, output_path: Path) -> TtsBackend:
    if selected == "mock":
        return MockTtsBackend(output_path)
    if selected == "kokoro":
        return KokoroTtsBackend(output_path, kokoro_url())
    raise RuntimeError(TTS_BACKEND_SELECTION_ERROR)


def mock_tts_voice_allowed(voice: str, *, explicit_override: bool) -> bool:
    """Mock presets, plus a selected Kokoro voice id for an explicit preview."""
    if voice in MOCK_TTS_VOICE_IDS:
        return True
    return explicit_override and _KOKORO_VOICE_ID.fullmatch(voice) is not None


def tts_project_for(session: Session, project_id: str | None) -> Project:
    """Resolve the speech job's project; §19 bodies may omit it (narration library)."""
    if project_id is not None:
        return get_or_404(session, Project, project_id)
    project = session.get(Project, TTS_LIBRARY_PROJECT_ID)
    if project is None:
        project = Project(
            id=TTS_LIBRARY_PROJECT_ID,
            name=TTS_LIBRARY_PROJECT_NAME,
            settings_json=Settings().model_dump_json(),
        )
        session.add(project)
        session.commit()
        session.refresh(project)
    return project


def tts_job_asset_ids(job: TtsJob) -> list[str]:
    if not job.output_json:
        return []
    try:
        data = json.loads(job.output_json)
    except ValueError:
        return []
    ids = data.get("asset_ids") if isinstance(data, dict) else None
    if isinstance(ids, list):
        return [value for value in ids if isinstance(value, str)]
    asset_id = data.get("asset_id") if isinstance(data, dict) else None
    return [asset_id] if isinstance(asset_id, str) else []


def tts_job_json(job: TtsJob) -> dict[str, Any]:
    asset_ids = tts_job_asset_ids(job)
    return {
        "job_id": job.id,
        "project_id": job.project_id,
        "status": job.status,
        "progress": job.progress,
        "stage": job.stage,
        "asset_id": asset_ids[0] if asset_ids else None,
        "asset_ids": asset_ids,
        "error": job.error,
        "model": job.model_id,
        "backend": job.backend,
        "mock": job.mock,
        "mock_speech": job.mock_speech,
        "mock_clone_preview": job.mock_clone_preview,
        "voice": job.voice,
        "text": job.text,
        "speed": job.speed,
        "reference_asset_id": job.reference_asset_id,
        "consent_recorded_at": job.consent_recorded_at,
        "created_at": job.created_at,
        "completed_at": job.completed_at,
    }


def discard_tts_output(output_path: Path) -> None:
    output_path.unlink(missing_ok=True)
    output_path.with_name(f"{output_path.name}.part").unlink(missing_ok=True)


async def run_tts_job(job_id: str, output_path: Path, backend: TtsBackend) -> None:
    engine = app.state.engine
    with Session(engine) as session:
        job = session.get(TtsJob, job_id)
        if job is None:
            return
        if job.cancel_requested:
            job.status, job.stage, job.completed_at = "cancelled", "cancelled", now()
            session.add(job)
            session.commit()
            return
        job.status, job.stage, job.progress = "running", "rendering", 0
        job.started_at = now()
        session.add(job)
        session.commit()
    try:
        with Session(engine) as session:
            job = session.get(TtsJob, job_id)
            if job is None:
                return
            request = TtsRequest.model_validate_json(job.request_json)
            model_id = job.model_id

        async def progress(value: int, stage: str) -> None:
            with Session(engine) as session:
                job = session.get(TtsJob, job_id)
                if job is None or job.cancel_requested:
                    raise asyncio.CancelledError
                job.progress, job.stage = max(0, min(99, value)), stage
                session.add(job)
                session.commit()

        result = await backend.generate(request, progress)
        with Session(engine) as session:
            job = session.get(TtsJob, job_id)
            if job is None or job.cancel_requested:
                discard_tts_output(output_path)
                if job is not None:
                    job.status, job.stage, job.completed_at = (
                        "cancelled",
                        "cancelled",
                        now(),
                    )
                    session.add(job)
                    session.commit()
                return
            project = session.get(Project, job.project_id)
            if project is None:
                raise RuntimeError("Project was deleted before speech generation finished")
            is_mock = backend.name == "mock"
            path = Path(result.output_path).resolve()
            if not path.is_relative_to(data_dir()) or not path.is_file():
                raise RuntimeError("TTS backend did not write a valid output file")
            duration = wav_duration(path)
            if duration is None or duration <= 0:
                raise RuntimeError("TTS backend wrote an invalid WAV file")
            metadata = {
                **result.metadata,
                "backend": backend.name,
                "mock": is_mock,
                "mock_speech": is_mock,
                "voice": request.voice,
                "text": request.text,
                "speed": request.speed,
                "model": model_id,
                "duration_s": duration,
                "mock_clone_preview": job.mock_clone_preview,
                "reference_asset_id": job.reference_asset_id,
            }
            if job.mock_clone_preview:
                metadata["experimental"] = True
            asset = Asset(
                project_id=job.project_id,
                song_id=None,
                generation_id=None,
                kind="speech",
                path=str(path),
                mime="audio/wav",
                duration_s=duration,
                metadata_json=json.dumps(metadata),
            )
            session.add(asset)
            session.flush()
            job.status, job.stage, job.progress = "succeeded", "done", 100
            job.completed_at = now()
            job.output_json = json.dumps(
                {"asset_id": asset.id, "asset_ids": [asset.id]}
            )
            session.add(job)
            session.commit()
    except asyncio.CancelledError:
        discard_tts_output(output_path)
        with Session(engine) as session:
            job = session.get(TtsJob, job_id)
            if job is not None and job.status != "succeeded":
                job.status, job.stage, job.completed_at = (
                    "cancelled",
                    "cancelled",
                    now(),
                )
                job.error = "Speech generation was cancelled"
                session.add(job)
                session.commit()
        raise
    except Exception as exc:
        discard_tts_output(output_path)
        with Session(engine) as session:
            job = session.get(TtsJob, job_id)
            if job is not None and job.status not in ("succeeded", "cancelled"):
                job.status, job.stage, job.error, job.completed_at = (
                    "failed",
                    "failed",
                    str(exc),
                    now(),
                )
                session.add(job)
                session.commit()
    finally:
        app.state.tts_tasks.pop(job_id, None)
        app.state.tts_backends.pop(job_id, None)


async def queued_tts_job(job_id: str, output_path: Path, backend: TtsBackend) -> None:
    """Run one speech render at a time, keeping later jobs queued."""
    try:
        async with app.state.tts_slot:
            await run_tts_job(job_id, output_path, backend)
    finally:
        app.state.tts_tasks.pop(job_id, None)


async def stop_tts_job(job_id: str) -> None:
    backend = app.state.tts_backends.get(job_id)
    if backend is not None:
        await backend.cancel()
    task = app.state.tts_tasks.get(job_id)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def tts_health_hint(health: TtsHealth) -> str:
    if health.status == "loading":
        return KOKORO_TTS_LOADING_HINT
    return KOKORO_TTS_INSTALL_HINT


@dataclass
class VideoAssetRef:
    asset_id: str
    kind: str
    path: Path
    duration_s: float | None
    metadata: dict[str, Any]
    created_at: datetime


@dataclass
class VideoComposition:
    images: list[VideoAssetRef] = dataclass_field(default_factory=list)
    footage: VideoAssetRef | None = None
    narration: list[VideoAssetRef] = dataclass_field(default_factory=list)
    music: list[VideoAssetRef] = dataclass_field(default_factory=list)
    sfx: list[VideoAssetRef] = dataclass_field(default_factory=list)
    image_durations: list[float] = dataclass_field(default_factory=list)
    timeline_s: float | None = None
    timeline_source: str = "unknown"
    visual_duration_s: float | None = None

    def contributing(self) -> list[tuple[VideoAssetRef, str]]:
        entries: list[tuple[VideoAssetRef, str]] = []
        entries.extend((asset, "visual") for asset in self.images)
        if self.footage is not None:
            entries.append((self.footage, "visual"))
        entries.extend((asset, "narration") for asset in self.narration)
        entries.extend((asset, "music") for asset in self.music)
        entries.extend((asset, "sfx") for asset in self.sfx)
        return entries


def _video_asset_ref(
    session: Session,
    asset_id: str,
    expected_kind: str,
    label: str,
    project_id: str,
) -> VideoAssetRef:
    asset = session.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(404, f"{label} asset not found")
    if asset.project_id != project_id:
        raise HTTPException(422, f"{label} asset does not belong to this project")
    if asset.kind != expected_kind:
        raise HTTPException(422, f"{label} asset must have kind '{expected_kind}'")
    path = safe_path(asset.path)
    if not path.is_file():
        raise HTTPException(404, f"{label} asset file is missing")
    try:
        metadata = json.loads(asset.metadata_json)
    except ValueError:
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    duration = asset.duration_s
    if duration is None or not math.isfinite(duration) or duration <= 0:
        measured = wav_duration(path)
        duration = measured if measured is not None and _positive_finite(measured) else None
    return VideoAssetRef(
        asset_id=asset.id,
        kind=asset.kind,
        path=path,
        duration_s=duration,
        metadata=metadata,
        created_at=asset.created_at,
    )


def _positive_finite(value: float) -> bool:
    return math.isfinite(value) and value > 0


def _video_track_duration(assets: list[VideoAssetRef], label: str) -> float:
    total = 0.0
    for asset in assets:
        if asset.duration_s is None:
            raise HTTPException(422, f"{label} asset has no known duration")
        total += asset.duration_s
    return total


def resolve_video_composition(
    session: Session, body: VideoComposeCreate, project: Project
) -> VideoComposition:
    has_images = bool(body.image_asset_ids)
    has_footage = body.footage_asset_id is not None
    if not has_images and not has_footage:
        raise HTTPException(
            422,
            "Provide image_asset_ids for a slideshow or footage_asset_id for one clip",
        )
    if has_images and has_footage:
        raise HTTPException(
            422, "Provide either image_asset_ids or footage_asset_id, not both"
        )
    composition = VideoComposition()
    if has_images:
        composition.images = [
            _video_asset_ref(session, asset_id, "image", "Image", project.id)
            for asset_id in body.image_asset_ids
        ]
        composition.image_durations = [body.image_duration_s] * len(composition.images)
    if body.footage_asset_id is not None:
        composition.footage = _video_asset_ref(
            session, body.footage_asset_id, "footage", "Footage", project.id
        )
    composition.narration = [
        _video_asset_ref(session, asset_id, "speech", "Narration", project.id)
        for asset_id in body.narration_asset_ids
    ]
    composition.music = [
        _video_asset_ref(session, asset_id, "audio", "Music", project.id)
        for asset_id in body.music_asset_ids
    ]
    composition.sfx = [
        _video_asset_ref(session, asset_id, "sfx", "SFX", project.id)
        for asset_id in body.sfx_asset_ids
    ]
    narration_total = _video_track_duration(composition.narration, "Narration")
    music_total = _video_track_duration(composition.music, "Music")
    sfx_total = _video_track_duration(composition.sfx, "SFX")
    has_audio = bool(composition.narration or composition.music or composition.sfx)
    voice_total = max(narration_total, sfx_total)
    audio_total = max(voice_total, music_total)
    if has_audio:
        composition.timeline_s = audio_total
        composition.timeline_source = "audio"
    elif composition.images:
        composition.timeline_s = sum(composition.image_durations)
        composition.timeline_source = "slideshow"
    else:
        composition.timeline_s = None
        composition.timeline_source = "unknown"
    if composition.images:
        if composition.timeline_s is not None:
            natural = sum(composition.image_durations)
            if composition.timeline_s > natural:
                composition.image_durations[-1] += composition.timeline_s - natural
        composition.visual_duration_s = sum(composition.image_durations)
    return composition


def _job_output(job: VideoJob) -> dict[str, Any]:
    if not job.output_json:
        return {}
    try:
        payload = json.loads(job.output_json)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def set_video_stage(job: VideoJob, stage: str, progress: int | None = None) -> None:
    if progress is not None:
        ceiling = 100 if stage == "done" else 99
        job.progress = max(0, min(ceiling, progress))
    job.stage = stage
    try:
        stages = json.loads(job.stages_json or "[]")
    except ValueError:
        stages = []
    if not isinstance(stages, list):
        stages = []
    stages = [entry for entry in stages if isinstance(entry, str)]
    if not stages or stages[-1] != stage:
        stages.append(stage)
    job.stages_json = json.dumps(stages[-20:])


def video_job_json(job: VideoJob) -> dict[str, Any]:
    try:
        request = json.loads(job.request_json)
    except ValueError:
        request = {}
    if not isinstance(request, dict):
        request = {}
    output = _job_output(job)
    asset_id = output.get("asset_id")
    try:
        stages = json.loads(job.stages_json or "[]")
    except ValueError:
        stages = []
    if not isinstance(stages, list):
        stages = []
    return {
        "job_id": job.id,
        "project_id": job.project_id,
        "title": job.title,
        "status": job.status,
        "progress": job.progress,
        "stage": job.stage,
        "stages": [entry for entry in stages if isinstance(entry, str)],
        "asset_id": asset_id,
        "asset_ids": [asset_id] if isinstance(asset_id, str) else [],
        "error": job.error,
        "request": request,
        "video": {
            "ffmpeg_detected_path": job.ffmpeg_path,
            "ffmpeg_source": job.ffmpeg_source,
            "ducking": request.get("duck_music"),
            "ducking_applied": output.get("ducking_applied"),
            "loudness": request.get("normalize_loudness"),
            "loudness_applied": output.get("loudness_applied"),
            "loudness_skipped_reason": output.get("loudness_skipped_reason"),
            "resolution": request.get("resolution"),
            "fps": request.get("fps"),
            "timeline_s": output.get("timeline_s"),
            "duration_source": output.get("duration_source"),
            "child_pid": output.get("child_pid"),
            "child_returncode": output.get("child_returncode"),
        },
        "created_at": job.created_at,
        "started_at": job.started_at,
        "completed_at": job.completed_at,
    }


def video_render_dir(project_id: str, job_id: str) -> Path:
    root = (
        data_dir() / "projects" / project_id / "video" / "renders" / job_id
    ).resolve()
    if not root.is_relative_to(data_dir()):
        raise RuntimeError("Video render path escaped the data directory")
    return root


def discard_video_render(project_id: str, job_id: str) -> None:
    root = (
        data_dir() / "projects" / project_id / "video" / "renders" / job_id
    ).resolve()
    if not root.is_relative_to(data_dir()):
        return
    if root == (data_dir() / "projects" / project_id / "video" / "renders").resolve():
        return
    shutil.rmtree(root, ignore_errors=True)


def mark_video_cancelled(job_id: str, error: str = "Video render was cancelled") -> None:
    with Session(app.state.engine) as session:
        job = session.get(VideoJob, job_id)
        if job is None or job.status in {"succeeded", "failed"}:
            return
        if job.status != "cancelled":
            job.status = "cancelled"
            set_video_stage(job, "cancelled", job.progress)
            job.completed_at = job.completed_at or now()
        job.error = error
        session.add(job)
        session.commit()


def record_video_child(job_id: str, pid: int, returncode: int | None) -> None:
    with Session(app.state.engine) as session:
        job = session.get(VideoJob, job_id)
        if job is None:
            return
        payload = _job_output(job)
        payload["child_pid"] = pid
        payload["child_returncode"] = returncode
        job.output_json = json.dumps(payload)
        session.add(job)
        session.commit()


def _update_video_progress(job_id: str, stage: str, progress: int) -> None:
    with Session(app.state.engine) as session:
        job = session.get(VideoJob, job_id)
        if job is None or job.status != "running" or job.cancel_requested:
            return
        set_video_stage(job, stage, max(job.progress, progress))
        session.add(job)
        session.commit()


def _parse_ffmpeg_time(line: bytes) -> float | None:
    text = line.decode("utf-8", errors="replace").strip()
    if not text or "=" not in text:
        return None
    key, value = text.split("=", 1)
    if key in {"out_time_us", "out_time_ms"}:
        try:
            microseconds = int(value)
        except ValueError:
            return None
        if microseconds < 0:
            return None
        return microseconds / 1_000_000
    if key == "out_time":
        match = re.fullmatch(r"(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", value)
        if match is None:
            return None
        return (
            int(match.group(1)) * 3600
            + int(match.group(2)) * 60
            + float(match.group(3))
        )
    return None


def _video_error_text(exc: Exception) -> str:
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    return str(exc)


def _ffmpeg_log_tail(render_dir: Path) -> str:
    log = render_dir / "ffmpeg.log"
    try:
        return log.read_text(encoding="utf-8", errors="replace").strip()[-1000:]
    except OSError:
        return ""


async def kill_ffmpeg_child(proc: asyncio.subprocess.Process) -> None:
    """Kill and reap the exact child this app spawned (process tree on Windows)."""
    if proc.returncode is not None:
        return
    try:
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=15)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError, subprocess.SubprocessError, TimeoutError):
        pass
    try:
        proc.kill()
    except (OSError, ProcessLookupError):
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=10)
    except (OSError, TimeoutError):
        pass


def video_provenance(
    composition: VideoComposition,
    *,
    title: str,
    request: VideoComposeCreate,
    job: VideoJob,
    plan: VideoRenderPlan,
    duration_s: float | None,
    duration_source: str,
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    models: list[dict[str, Any]] = []
    registry_entries = {model["id"]: model for model in registry()}
    seen_models: set[str] = set()
    uploaded_visual = False
    mock_audio = False
    for asset, role in composition.contributing():
        metadata = asset.metadata
        is_upload = asset.kind in {"image", "footage"}
        backend = metadata.get("backend") or ("upload" if is_upload else "unknown")
        is_mock = bool(metadata.get("mock", backend == "mock"))
        model_id = metadata.get("model")
        registry_entry = (
            registry_entries.get(model_id) if isinstance(model_id, str) else None
        )
        if is_upload:
            uploaded_visual = True
        if is_mock and not is_upload:
            mock_audio = True
        if isinstance(model_id, str) and model_id and model_id not in seen_models:
            seen_models.add(model_id)
            if registry_entry is not None:
                models.append(
                    {
                        "id": model_id,
                        "name": registry_entry.get("name"),
                        "task": registry_entry.get("task"),
                        "weights_license": registry_entry.get("weights_license"),
                        "license": registry_entry.get("weights_license"),
                        "source_url": registry_entry.get("source_url"),
                        "attribution_required": bool(
                            registry_entry.get("attribution_required")
                        ),
                    }
                )
            else:
                models.append(
                    {
                        "id": model_id,
                        "name": model_id,
                        "task": None,
                        "weights_license": None,
                        "license": None,
                        "source_url": None,
                        "attribution_required": False,
                        "unregistered": True,
                    }
                )
        entries.append(
            {
                "asset_id": asset.asset_id,
                "kind": asset.kind,
                "role": role,
                "filename": metadata.get("original_filename") or asset.asset_id,
                "backend": backend,
                "mock": is_mock,
                "model": model_id if isinstance(model_id, str) else None,
                "model_name": registry_entry.get("name") if registry_entry else None,
                "license": (
                    registry_entry.get("weights_license") if registry_entry else None
                ),
                "attribution_required": bool(
                    registry_entry.get("attribution_required")
                )
                if registry_entry
                else False,
                "duration_s": asset.duration_s,
                "metadata": metadata,
            }
        )
    notes = []
    if uploaded_visual:
        notes.append(
            "Uploaded images and footage are user-provided; this sidecar makes "
            "no claim about how they were created."
        )
    if mock_audio:
        notes.append(
            "Some contributing audio is deterministic mock preview audio (mock), "
            "not output from the listed models."
        )
    notes.append("No visual-content claims are made.")
    speech = bool(composition.narration)
    return {
        "app": "OpenMusic Studio",
        "kind": "video",
        "title": title,
        "created_at": now().isoformat(),
        "ai_generated": True,
        "ai_generated_scope": "generated audio and the composition/render pipeline",
        "composition": (
            "Video assembled by OpenMusic Studio from the contributing assets "
            "listed below."
        ),
        "video": {
            "ffmpeg_detected_path": job.ffmpeg_path,
            "ffmpeg_source": job.ffmpeg_source,
            "ducking": plan.ducking_applied,
            "ducking_requested": request.duck_music,
            "loudness": plan.loudness_applied,
            "loudness_requested": request.normalize_loudness,
            "loudness_skipped_reason": plan.loudness_skipped_reason,
            "resolution": request.resolution,
            "fps": request.fps,
            "image_duration_s": request.image_duration_s,
            "visual_source": plan.visual_source,
            "timeline_s": duration_s,
            "duration_source": duration_source,
        },
        "assets": entries,
        "models": models,
        "speech_contributed": speech,
        "article_50_disclosure": SPEECH_ARTICLE_50_DISCLOSURE if speech else None,
        "notes": notes,
    }


def video_notice(provenance: dict[str, Any]) -> str:
    attributed = [
        model
        for model in provenance["models"]
        if model.get("attribution_required")
    ]
    notice = notice_text(attributed)
    notice += (
        "\nVideo composition\n-----------------\n"
        "Assembled by OpenMusic Studio from the contributing assets listed in "
        "the provenance sidecar next to this file.\n"
    )
    for note in provenance["notes"]:
        notice += f"{note}\n"
    if provenance["speech_contributed"]:
        notice += (
            "\nEU AI Act Article 50 disclosure:\n"
            f"{SPEECH_ARTICLE_50_DISCLOSURE}\n"
        )
    return notice


async def run_video_job(job_id: str) -> None:
    engine = app.state.engine
    proc: asyncio.subprocess.Process | None = None
    reader: asyncio.Task | None = None
    render_dir: Path | None = None
    project_id: str | None = None
    measured_s: float | None = None
    try:
        with Session(engine) as session:
            job = session.get(VideoJob, job_id)
            if job is None:
                return
            if job.cancel_requested:
                job.status, job.completed_at = "cancelled", now()
                set_video_stage(job, "cancelled", job.progress)
                job.error = "Video render was cancelled"
                session.add(job)
                session.commit()
                return
            request = VideoComposeCreate.model_validate_json(job.request_json)
            project = session.get(Project, job.project_id)
            if project is None:
                raise RuntimeError("Project was deleted before the video render started")
            composition = resolve_video_composition(session, request, project)
            executable = job.ffmpeg_path
            if not executable:
                raise RuntimeError("FFmpeg path was not recorded for this job")
            project_id = job.project_id
            job.status, job.started_at = "running", now()
            set_video_stage(job, "composing", 2)
            session.add(job)
            session.commit()

        render_dir = video_render_dir(project_id, job_id)
        render_dir.mkdir(parents=True, exist_ok=True)
        output_part = render_dir / f"{job_id}.mp4.part"
        plan = build_video_ffmpeg_args(
            image_paths=[asset.path for asset in composition.images],
            image_durations=composition.image_durations,
            footage_path=composition.footage.path if composition.footage else None,
            narration_paths=[asset.path for asset in composition.narration],
            music_paths=[asset.path for asset in composition.music],
            sfx_paths=[asset.path for asset in composition.sfx],
            timeline_s=composition.timeline_s,
            resolution=request.resolution,
            fps=request.fps,
            duck_music=request.duck_music,
            normalize_loudness=request.normalize_loudness,
            output_path=output_part,
        )
        stderr_path = render_dir / "ffmpeg.log"
        with stderr_path.open("wb") as stderr_file:
            command = ffmpeg_command(executable, plan.args)
            process_kwargs: dict[str, Any] = {}
            if os.name == "nt":
                process_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                process_kwargs["start_new_session"] = True
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr_file,
                **process_kwargs,
            )
            app.state.video_procs[job_id] = proc
            record_video_child(job_id, proc.pid, None)
            with Session(engine) as session:
                spawn_job = session.get(VideoJob, job_id)
                cancel_now = spawn_job is not None and spawn_job.cancel_requested
            if cancel_now:
                raise asyncio.CancelledError
            _update_video_progress(job_id, "encoding", 10)

            timeline = composition.timeline_s

            async def consume_progress() -> None:
                nonlocal measured_s
                assert proc is not None and proc.stdout is not None
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        return
                    elapsed = _parse_ffmpeg_time(line)
                    if elapsed is None:
                        continue
                    measured_s = elapsed
                    if timeline is not None and timeline > 0:
                        percent = 10 + int(
                            85 * min(max(elapsed, 0.0) / timeline, 1.0)
                        )
                    else:
                        percent = 10
                    _update_video_progress(
                        job_id, "encoding", max(10, min(95, percent))
                    )

            reader = asyncio.create_task(consume_progress())
            try:
                await asyncio.wait_for(
                    proc.wait(), timeout=VIDEO_RENDER_TIMEOUT_S
                )
            except TimeoutError:
                await kill_ffmpeg_child(proc)
                raise RuntimeError(
                    "FFmpeg exceeded the 20-minute video render limit"
                ) from None
            try:
                await asyncio.wait_for(reader, timeout=5)
            except TimeoutError:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            reader = None
            if proc.returncode != 0:
                detail = _ffmpeg_log_tail(render_dir)
                raise RuntimeError(
                    f"FFmpeg render failed (exit {proc.returncode}): "
                    f"{detail or 'no error output'}"
                )

        if not output_part.is_file() or output_part.stat().st_size == 0:
            raise RuntimeError("FFmpeg did not produce the rendered video")

        with Session(engine) as session:
            job = session.get(VideoJob, job_id)
            if job is None:
                return
            if job.cancel_requested:
                job.status, job.completed_at = "cancelled", now()
                set_video_stage(job, "cancelled", job.progress)
                job.error = "Video render was cancelled"
                session.add(job)
                session.commit()
                if project_id is not None:
                    discard_video_render(project_id, job_id)
                return
            final_path = render_dir / f"{job_id}.mp4"
            duration_s = (
                composition.timeline_s
                if composition.timeline_s is not None
                else measured_s
            )
            if composition.timeline_source == "audio":
                duration_source = "audio_timeline"
            elif composition.timeline_source == "slideshow":
                duration_source = "slideshow"
            elif measured_s is not None:
                duration_source = "ffmpeg_progress"
            else:
                duration_source = "unknown"
            provenance = video_provenance(
                composition,
                title=request.title,
                request=request,
                job=job,
                plan=plan,
                duration_s=duration_s,
                duration_source=duration_source,
            )
            (final_path.with_suffix(".json")).write_text(
                json.dumps(provenance, indent=2), encoding="utf-8"
            )
            (render_dir / "NOTICE.txt").write_text(
                video_notice(provenance), encoding="utf-8"
            )
            os.replace(output_part, final_path)
            (render_dir / "ffmpeg.log").unlink(missing_ok=True)
            metadata = {
                "job_id": job_id,
                "title": request.title,
                "video": provenance["video"],
                "contributing_asset_ids": [
                    entry["asset_id"] for entry in provenance["assets"]
                ],
                "models": provenance["models"],
                "speech_contributed": provenance["speech_contributed"],
                # The MP4 itself is a real FFmpeg render; only some contributing
                # audio may be mock. Per-asset flags live in the provenance list.
                "mock": False,
                "mock_audio": any(
                    entry["mock"] and entry["kind"] in {"speech", "audio", "sfx"}
                    for entry in provenance["assets"]
                ),
                "duration_source": duration_source,
                "provenance_path": str(final_path.with_suffix(".json")),
                "notice_path": str(render_dir / "NOTICE.txt"),
            }
            asset = Asset(
                id=job_id,
                project_id=job.project_id,
                song_id=None,
                generation_id=None,
                kind="video",
                path=str(final_path),
                mime="video/mp4",
                duration_s=duration_s,
                metadata_json=json.dumps(metadata),
            )
            session.add(asset)
            payload = _job_output(job)
            payload.update(
                {
                    "asset_id": asset.id,
                    "timeline_s": duration_s,
                    "duration_source": duration_source,
                    "ducking_applied": plan.ducking_applied,
                    "loudness_applied": plan.loudness_applied,
                    "loudness_skipped_reason": plan.loudness_skipped_reason,
                    "child_pid": proc.pid,
                    "child_returncode": proc.returncode,
                }
            )
            job.output_json = json.dumps(payload)
            job.status, job.completed_at = "succeeded", now()
            set_video_stage(job, "done", 100)
            session.add(job)
            session.commit()
    except asyncio.CancelledError:
        if proc is not None:
            await kill_ffmpeg_child(proc)
        if project_id is not None:
            discard_video_render(project_id, job_id)
        mark_video_cancelled(job_id)
        raise
    except Exception as exc:
        if proc is not None:
            await kill_ffmpeg_child(proc)
        if project_id is not None:
            discard_video_render(project_id, job_id)
        with Session(engine) as session:
            job = session.get(VideoJob, job_id)
            if job is not None and job.status != "succeeded":
                if job.status != "cancelled":
                    job.status = "failed"
                    set_video_stage(job, "failed", job.progress)
                    job.error = _video_error_text(exc)[:2000]
                    job.completed_at = now()
                payload = _job_output(job)
                if proc is not None:
                    payload["child_pid"] = proc.pid
                    payload["child_returncode"] = proc.returncode
                job.output_json = json.dumps(payload)
                session.add(job)
                session.commit()
    finally:
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        app.state.video_procs.pop(job_id, None)
        app.state.video_tasks.pop(job_id, None)


async def queued_video_job(job_id: str) -> None:
    """Run one FFmpeg render at a time, keeping later jobs queued."""
    try:
        async with app.state.video_slot:
            await run_video_job(job_id)
    except asyncio.CancelledError:
        with Session(app.state.engine) as session:
            job = session.get(VideoJob, job_id)
            project_id = job.project_id if job is not None else None
        if project_id is not None:
            discard_video_render(project_id, job_id)
        mark_video_cancelled(job_id)
        raise
    finally:
        app.state.video_tasks.pop(job_id, None)


async def stop_video_job(job_id: str) -> None:
    proc = app.state.video_procs.get(job_id)
    if proc is not None:
        await kill_ffmpeg_child(proc)
    task = app.state.video_tasks.get(job_id)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if proc is not None:
        record_video_child(job_id, proc.pid, proc.returncode)


def notice_text(models: list[dict[str, Any]]) -> str:
    lines = [
        "OpenMusic Studio",
        "================",
        "",
        "This audio was generated with OpenMusic Studio, a local-first AI music studio.",
        "It was created with the model(s) listed below. Attribution is required.",
        "",
    ]
    for model in models:
        license_summary = model.get("license_attribution") or model.get("weights_license")
        lines.extend(
            [
                f"- {model['name']} ({model['id']})",
                f"  License: {license_summary}",
                f"  Source: {model.get('source_url')}",
            ]
        )
        if model.get("license_copyright"):
            lines.append(f"  Copyright: {model['license_copyright']}")
        if model.get("license_url"):
            lines.append(f"  License text: {model['license_url']}")
        caveat = model.get("license_runtime_caveat")
        if caveat:
            lines.append(f"  Runtime note: {caveat}")
        lines.append("")
    if not models:
        lines.extend(["No attribution-required registry models were involved.", ""])
    return "\n".join(lines).rstrip() + "\n"


def export_attributions(
    session: Session, song: Song, generation: Generation | None, asset_metadata: dict[str, Any]
) -> list[dict[str, Any]]:
    """Every attribution-required registry model involved in this generation."""
    ids = [song.model_id]

    def add(model_id: Any) -> None:
        if isinstance(model_id, str) and model_id and model_id not in ids:
            ids.append(model_id)

    add(asset_metadata.get("model"))
    if generation is not None:
        try:
            request = MusicRequest.model_validate_json(generation.input_json)
        except ValueError:
            request = None
        if request is not None and request.reference_asset_id:
            reference = session.get(Asset, request.reference_asset_id)
            reference_song = session.get(Song, reference.song_id) if reference else None
            if reference_song is not None:
                add(reference_song.model_id)
    entries = {model["id"]: model for model in registry()}
    return [
        entries[model_id]
        for model_id in ids
        if entries.get(model_id, {}).get("attribution_required")
    ]


def parse_date_bound(value: str, *, end: bool) -> datetime:
    text = value.strip()
    if len(text) == 10:
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise HTTPException(422, "Invalid date filter") from None
        moment = datetime(day.year, day.month, day.day, tzinfo=UTC)
        if end:
            moment = moment.replace(hour=23, minute=59, second=59, microsecond=999999)
        return moment
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(422, "Invalid date filter") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def write_dataset_sidecars(
    target_audio: Path,
    *,
    prompt: str,
    title: str,
    instrumental: bool,
    lyrics: str | None,
) -> None:
    stem = target_audio.stem
    caption = prompt.strip() or title.strip() or "openmusic track"
    (target_audio.parent / f"{stem}.caption.txt").write_text(caption, encoding="utf-8")
    lyrics_text = (lyrics or "").strip()
    if not instrumental and lyrics_text and lyrics_text != "[Instrumental]":
        (target_audio.parent / f"{stem}.lyrics.txt").write_text(lyrics_text, encoding="utf-8")


def stage_lora_audio_files(
    pairs: list[tuple[Path, Path, Song]],
) -> None:
    for source, target, song in pairs:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        write_dataset_sidecars(
            target,
            prompt=song.prompt,
            title=song.title,
            instrumental=song.instrumental,
            lyrics=song.lyrics,
        )


def lora_source_asset(session: Session, song_id: str) -> Asset:
    """The newest succeeded primary audio asset of one song."""
    song = get_or_404(session, Song, song_id)
    generations = session.exec(
        select(Generation)
        .where(Generation.song_id == song.id, Generation.status == "succeeded")
        .order_by(Generation.version.desc())
    ).all()
    for generation in generations:
        try:
            output = json.loads(generation.output_json or "{}")
        except ValueError:
            output = {}
        asset_id = output.get("asset_id")
        asset = session.get(Asset, asset_id) if isinstance(asset_id, str) else None
        if asset is None or asset.kind != "audio":
            asset = session.exec(
                select(Asset)
                .where(Asset.generation_id == generation.id, Asset.kind == "audio")
                .order_by(Asset.created_at)
            ).first()
        if asset is not None:
            return asset
    raise HTTPException(409, f"Song '{song.title}' has no succeeded audio to train on yet")


async def ensure_backend(model_id: str, params: Params | None, selected: str) -> None:
    if selected == "acestep":
        checkpoint_for(model_id)
        if params is not None and params.duration_s < 10:
            raise HTTPException(422, "ACE-Step duration must be at least 10 seconds")
        try:
            backend = make_backend(data_dir() / "unused.wav", selected=selected)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(503, f"ACE-Step configuration error: {exc}") from exc
        if not await backend.is_available():
            raise HTTPException(
                503, "ACE-Step is not available. Start the local ACE-Step server and retry."
            )


def music_capabilities(selected: str) -> dict[str, Any]:
    return {
        "repaint": True,
        "cover": True,
        "extend": selected == "mock",
        "max_variants": 8,
    }


@app.get("/api/health")
async def health() -> dict:
    selected = music_backend()
    backends: dict[str, Any] = {
        "music": selected,
        "music_available": True,
        "music_capabilities": music_capabilities(selected),
    }
    if selected == "acestep":
        url = os.environ.get("ACESTEP_API_URL", "http://127.0.0.1:8001")
        try:
            backend = make_backend(data_dir() / "unused.wav")
            backends["music_url"] = url
            backends["music_available"] = await backend.is_available()
        except (ValueError, RuntimeError) as exc:
            backends["music_available"] = False
            backends["music_error"] = str(exc)
    return {"status": "ok", "version": "1.0.0", "backends": backends}


@app.post("/api/backend")
async def backend_select(body: BackendSelect, request: Request) -> dict:
    global _music_backend_override
    assert_same_origin(request)
    async with app.state.backend_lock:
        jobs = getattr(app.state, "jobs", None) or {}
        if jobs:
            raise HTTPException(409, "Cannot switch backend while generations are active")
        _music_backend_override = body.music
        return await health()


@app.get("/api/system")
def system() -> dict:
    ffmpeg = ffmpeg_executable()
    demucs = demucs_path()
    return {
        "platform": sys.platform,
        "python": platform.python_version(),
        "gpu": None,
        "ffmpeg": {"found": bool(ffmpeg), "path": ffmpeg},
        "video": {
            "available": bool(ffmpeg),
            "hint": None if ffmpeg else FFMPEG_MISSING_MESSAGE,
        },
        "demucs": {"found": bool(demucs), "path": demucs, "hint": DEMUCS_INSTALL_HINT},
        "disk_free_gb": round(shutil.disk_usage(data_dir()).free / 1024**3, 1),
        "data_dir": str(data_dir()),
    }


@app.get("/api/models")
def models(project_id: str | None = Query(None)) -> dict:
    keys = (
        "weights_license",
        "commercial_ok",
        "revenue_cap_usd",
        "mau_cap",
        "territory_exclusions",
        "attribution_required",
        "watermark_required",
    )
    with Session(app.state.engine) as session:
        items = []
        for m in registry():
            incomplete = snapshot_incomplete(m)
            digest = None if incomplete else snapshot_digest(m)
            accepted = False
            if project_id and not incomplete:
                accepted = license_accepted(session, m, project_id)
            items.append(
                {
                    **m,
                    "installed": False,
                    "license_snapshot_incomplete": incomplete,
                    "license_snapshot_hash": digest,
                    "license_accepted": accepted,
                    "license": {k: m.get(k) for k in keys},
                }
            )
    return {"items": items, "total": len(items)}


@app.post("/api/models/{model_id}/accept-license")
def accept_license(model_id: str, body: AcceptLicense, request: Request) -> dict:
    assert_same_origin(request)
    model = find_model(model_id)
    if snapshot_incomplete(model):
        raise HTTPException(409, "Incomplete license snapshots cannot be accepted")
    digest = snapshot_digest(model)
    if body.license_hash.lower() != digest.lower():
        raise HTTPException(409, "License hash does not match the current snapshot")
    with Session(app.state.engine) as s:
        get_or_404(s, Project, body.project_id)
        for stale in s.exec(
            select(LicenseAcceptance).where(
                LicenseAcceptance.model_id == model_id,
                LicenseAcceptance.project_id == body.project_id,
            )
        ):
            s.delete(stale)
        record = LicenseAcceptance(
            model_id=model_id,
            project_id=body.project_id,
            license_hash=digest,
        )
        s.add(record)
        s.commit()
        s.refresh(record)
        return {"accepted": True, "accepted_at": record.accepted_at, "license_hash": digest}


@app.get("/api/licenses/{model_id}", response_class=PlainTextResponse)
def license_text(model_id: str) -> str:
    model = find_model(model_id)
    body = snapshot_path(model).read_bytes().replace(b"\r\n", b"\n")
    return body.decode("utf-8")


@app.post("/api/presets", status_code=201)
def preset_create(body: PresetCreate, request: Request) -> dict:
    assert_same_origin(request)
    data_json = validate_preset_data(body.kind, body.data)
    with Session(app.state.engine) as s:
        row = Preset(name=body.name, kind=body.kind, data_json=data_json)
        s.add(row)
        s.commit()
        s.refresh(row)
        return preset_json(row)


@app.get("/api/presets")
def presets(kind: Literal["style", "persona", "lyrics"] | None = None) -> dict:
    with Session(app.state.engine) as s:
        statement = select(Preset)
        if kind is not None:
            statement = statement.where(Preset.kind == kind)
        items = s.exec(statement.order_by(Preset.created_at)).all()
        return {"items": [preset_json(row) for row in items], "total": len(items)}


@app.patch("/api/presets/{preset_id}")
def preset_patch(preset_id: str, body: PresetPatch, request: Request) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        row = get_or_404(s, Preset, preset_id)
        fields = body.model_fields_set
        if "name" in fields:
            if body.name is None:
                raise HTTPException(422, "name cannot be null")
            row.name = body.name
        if "data" in fields:
            if body.data is None:
                raise HTTPException(422, "data cannot be null")
            row.data_json = validate_preset_data(row.kind, body.data)
        s.add(row)
        s.commit()
        s.refresh(row)
        return preset_json(row)


@app.delete("/api/presets/{preset_id}")
def preset_delete(preset_id: str, request: Request) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        row = get_or_404(s, Preset, preset_id)
        s.delete(row)
        s.commit()
    return {"deleted": True}


@app.post("/api/lora/dataset")
async def lora_dataset(body: LoraDatasetCreate, request: Request) -> dict:
    assert_same_origin(request)
    dataset_name = body.name.strip()
    if not dataset_name:
        raise HTTPException(422, "Dataset name cannot be blank")
    proxy = await lora_or_409()
    dataset_dir = lora_staging_root() / uid()
    audio_dir = dataset_dir / "audio"
    tensor_dir = dataset_dir / "tensors"
    dataset_path = dataset_dir / "dataset.json"
    try:
        with Session(app.state.engine) as s:
            pairs: list[tuple[Path, Path, Song]] = []
            staged_instrumental: list[bool] = []
            for index, song_id in enumerate(body.song_ids):
                asset = lora_source_asset(s, song_id)
                song = get_or_404(s, Song, song_id)
                source = audio_asset_file(asset, "Training audio not found")
                pairs.append((source, audio_dir / f"{index:02d}-{source.name}", song))
                staged_instrumental.append(song.instrumental)
        audio_dir.mkdir(parents=True, exist_ok=True)
        tensor_dir.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(stage_lora_audio_files, pairs)
        scan_payload: dict[str, Any] = {
            "audio_dir": str(audio_dir),
            "dataset_name": dataset_name,
            "all_instrumental": all(staged_instrumental),
        }
        custom_tag = (body.custom_tag or "").strip()
        if custom_tag:
            scan_payload["custom_tag"] = custom_tag
        await proxy_data(proxy.dataset_scan(scan_payload), map_safe_root=True)
        await proxy_data(
            proxy.dataset_save(
                {"save_path": str(dataset_path), "dataset_name": dataset_name}
            ),
            map_safe_root=True,
        )
        if proxy.health_data.get("models_initialized") is False:
            await proxy_data(proxy.init_models())
        preprocess = await proxy_data(
            proxy.dataset_preprocess_async({"output_dir": str(tensor_dir)}),
            map_safe_root=True,
        )
        total = preprocess.get("total")
        preprocess_message = str(preprocess.get("message", ""))
        if _is_safe_root_detail(preprocess_message):
            raise HTTPException(409, ACESTEP_WORKDIR_CONFLICT_MESSAGE)
        if total == 0 or "No labeled samples" in preprocess_message:
            shutil.rmtree(dataset_dir, ignore_errors=True)
            raise HTTPException(
                409,
                preprocess_message or "ACE-Step found no labeled samples to preprocess",
            )
        task_id = preprocess.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise HTTPException(502, "ACE-Step did not return a preprocess task ID")
        return {"task_id": task_id, "tensor_dir": str(tensor_dir)}
    except HTTPException:
        shutil.rmtree(dataset_dir, ignore_errors=True)
        raise
    except LoraUpstreamError as exc:
        shutil.rmtree(dataset_dir, ignore_errors=True)
        status = 404 if exc.status_code == 404 else 502
        raise HTTPException(status, str(exc)) from exc
    except OSError as exc:
        shutil.rmtree(dataset_dir, ignore_errors=True)
        raise HTTPException(500, f"Could not prepare the training dataset: {exc}") from exc


@app.get("/api/lora/preprocess/{task_id}")
async def lora_preprocess(task_id: str) -> dict:
    proxy = await lora_or_409()
    status = await proxy_data(proxy.preprocess_status(task_id), map_safe_root=True)
    if str(status.get("status", "")).casefold() in {"failed", "error"}:
        detail = f"{status.get('error') or ''} {status.get('progress') or ''}"
        if _is_safe_root_detail(detail):
            raise HTTPException(409, ACESTEP_WORKDIR_CONFLICT_MESSAGE)
    return status


@app.post("/api/lora/train")
async def lora_train(body: LoraTrainCreate, request: Request) -> dict:
    assert_same_origin(request)
    proxy = await lora_or_409()
    tensor_dir = safe_lora_path(body.tensor_dir)
    output_dir = safe_lora_path(
        body.output_dir
        if body.output_dir is not None
        else str(lora_staging_root() / "output" / uid())
    )
    payload: dict[str, Any] = {"tensor_dir": str(tensor_dir)}
    if body.type == "lora":
        payload["lora_output_dir"] = str(output_dir)
        if body.lora_rank is not None:
            payload["lora_rank"] = body.lora_rank
        if body.lora_alpha is not None:
            payload["lora_alpha"] = body.lora_alpha
        optional = (
            "lora_dropout",
            "learning_rate",
            "train_epochs",
            "train_batch_size",
            "gradient_accumulation",
            "save_every_n_epochs",
            "training_seed",
            "use_fp8",
            "gradient_checkpointing",
            "training_shift",
        )
    else:
        payload["output_dir"] = str(output_dir)
        if body.lora_rank is not None:
            payload["lokr_linear_dim"] = body.lora_rank
        if body.lora_alpha is not None:
            payload["lokr_linear_alpha"] = body.lora_alpha
        optional = (
            "learning_rate",
            "train_epochs",
            "train_batch_size",
            "gradient_accumulation",
            "save_every_n_epochs",
            "training_seed",
            "gradient_checkpointing",
            "training_shift",
        )
    for field in optional:
        value = getattr(body, field)
        if value is not None:
            payload[field] = value
    rejection = lora_loaded_model_rejection(proxy.health_data.get("loaded_model"))
    if rejection:
        raise HTTPException(422, rejection)
    if proxy.health_data.get("models_initialized") is False:
        await proxy_data(proxy.init_models())
    return await proxy_data(
        proxy.training_start(payload, lokr=body.type == "lokr"),
        map_safe_root=True,
    )


@app.get("/api/lora/training/status")
async def lora_training_status() -> dict:
    proxy = await lora_or_409()
    return enrich_lora_training_status(await proxy_data(proxy.training_status()))


@app.post("/api/lora/training/stop")
async def lora_training_stop(request: Request) -> dict:
    assert_same_origin(request)
    proxy = await lora_or_409()
    return await proxy_data(proxy.training_stop())


@app.post("/api/lora/export")
async def lora_export(body: LoraExportCreate, request: Request) -> dict:
    assert_same_origin(request)
    proxy = await lora_or_409()
    lora_output_dir = safe_lora_path(body.lora_output_dir)
    export_path = resolve_lora_export_path(body.export_path)
    return await proxy_data(
        proxy.training_export(
            {
                "lora_output_dir": str(lora_output_dir),
                "export_path": str(export_path),
            }
        ),
        map_safe_root=True,
    )


@app.post("/api/stems")
async def stems_create(body: StemCreate, request: Request) -> dict:
    assert_same_origin(request)
    async with app.state.backend_lock:
        with Session(app.state.engine) as s:
            asset = get_or_404(s, Asset, body.asset_id)
            if asset.kind != "audio" or not asset.song_id:
                raise HTTPException(422, "Only generated audio can be separated")
            song = get_or_404(s, Song, asset.song_id)
            project = get_or_404(s, Project, song.project_id)
            audio_asset_file(asset, "Source audio not found")
            asset_id, project_id, song_id = asset.id, project.id, song.id
            settings = Settings.model_validate_json(project.settings_json)
        backend = make_stem_backend()
        if not await backend.is_available():
            raise HTTPException(409, DEMUCS_INSTALL_HINT)
        check_model(find_model(STEM_MODEL_ID), settings)
        job_id = uid()
        out_dir = data_dir() / "projects" / project_id / "songs" / song_id / "stems" / job_id
        app.state.stem_jobs[job_id] = {
            "asset_id": asset_id,
            "status": "queued",
            "progress": 0,
            "stage": "queued",
            "error": None,
            "stems": [],
        }
        task = asyncio.create_task(queued_stem_job(job_id, out_dir, backend))
        app.state.stem_tasks[job_id] = task
        return {"job_id": job_id}


@app.get("/api/stems/{job_id}")
def stem_get(job_id: str) -> dict:
    job = app.state.stem_jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "Stem job not found")
    return stem_job_json(job)


_BOUNDARY = re.compile(r'boundary="?([^";,]+)"?')


async def _read_limited_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(422, "Upload is larger than the 1 MiB limit")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(422, "Upload is larger than the 1 MiB limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _upload_file_bytes(body: bytes, content_type: str) -> bytes:
    """Extract the `file` part from multipart bytes without python-multipart.

    Phase 4 deliberately adds no dependencies; FastAPI's UploadFile helper
    requires python-multipart, so the one tiny MIDI upload is parsed here.
    """
    if not body:
        return b""
    lowered = content_type.casefold()
    if "multipart/form-data" not in lowered:
        if not lowered or lowered.startswith(("audio/", "application/octet-stream")):
            return body
        raise HTTPException(422, "Expected a multipart/form-data .mid upload")
    match = _BOUNDARY.search(content_type)
    if match is None:
        raise HTTPException(422, "Malformed multipart upload")
    delimiter = b"--" + match.group(1).strip().encode("latin-1")
    fallback: bytes | None = None
    for part in body.split(delimiter)[1:]:
        if part.startswith(b"--"):
            break
        part = part.lstrip(b"\r\n")
        headers, separator, payload = part.partition(b"\r\n\r\n")
        if not separator:
            continue
        header_text = headers.decode("latin-1", errors="replace")
        if "content-disposition" not in header_text.casefold():
            continue
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        if 'name="file"' in header_text or "name=file" in header_text:
            return payload
        if fallback is None and "filename" in header_text.casefold():
            fallback = payload
    if fallback is not None:
        return fallback
    raise HTTPException(422, "MIDI file field is missing")


@app.get("/api/vocal/voices")
async def vocal_voices() -> dict:
    items = [dict(preset) for preset in MOCK_VOICE_PRESETS]
    gate_reason = soulx_vocal_gate_block_reason()
    if gate_reason is not None:
        soulx = {
            "available": False,
            "status": "blocked",
            "busy": False,
            "install_hint": SOULX_INSTALL_HINT,
            "detail": gate_reason,
            "voice_id": SOULX_VOICE_ID,
        }
        return {"items": items, "total": len(items), "soulx": soulx}
    health = await probe_soulx_vocal_service()
    soulx = {
        "available": health.status == "ok",
        "status": health.status,
        "busy": health.busy,
        "install_hint": SOULX_INSTALL_HINT,
        "detail": health.detail,
        "voice_id": SOULX_VOICE_ID,
    }
    if health.status == "ok":
        items.append(dict(SOULX_VOICE_PRESET))
    return {"items": items, "total": len(items), "soulx": soulx}


@app.post("/api/vocal/midi")
async def vocal_midi(request: Request) -> dict:
    assert_same_origin(request)
    body = await _read_limited_body(request, MAX_MIDI_BYTES + 65536)
    data = _upload_file_bytes(body, request.headers.get("content-type", ""))
    if not data:
        raise HTTPException(422, "MIDI upload is empty")
    if len(data) > MAX_MIDI_BYTES:
        raise HTTPException(422, "MIDI file exceeds the 1 MiB limit")
    try:
        return parse_midi(data)
    except MidiParseError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/songs/{song_id}/vocal", status_code=201)
async def vocal_create(song_id: str, body: VocalRenderCreate, request: Request) -> dict:
    assert_same_origin(request)
    async with app.state.backend_lock:
        with Session(app.state.engine) as s:
            song = get_or_404(s, Song, song_id)
            soulx_requested = is_soulx_voice(body.voice)
            if soulx_requested:
                assert_soulx_vocal_allowed()
            if not soulx_requested and body.voice not in VOICE_IDS:
                raise HTTPException(422, f"Unknown vocal voice '{body.voice}'")
            for previous, current in zip(body.notes, body.notes[1:], strict=False):
                if current.start_s < previous.start_s:
                    raise HTTPException(422, "notes must be sorted by start_s")
                if (
                    previous.start_s + previous.duration_s
                    > current.start_s + 1e-6
                ):
                    raise HTTPException(422, "notes must not overlap")
            for override in body.per_note or []:
                if override.index >= len(body.notes):
                    raise HTTPException(
                        422, "per_note index is outside the notes array"
                    )
            if body.align_to_asset_id is not None:
                aligned = s.get(Asset, body.align_to_asset_id)
                if aligned is None:
                    raise HTTPException(404, "Alignment asset not found")
                if aligned.song_id != song.id or aligned.kind != "audio":
                    raise HTTPException(
                        422, "align_to_asset_id must be an audio asset of this song"
                    )

            reference_id: str | None = None
            reference_path: str | None = None
            reference_transcript: str | None = None
            reference_language = "en"
            consent_statement: str | None = None
            consent_recorded_at: datetime | None = None
            consent_content_sha256: str | None = None
            selected_backend = "mock"
            mock_clone_preview = False
            soulx_consent: SoulxConsent | None = None
            has_reference_request = (
                body.reference is not None or body.reference_asset_id is not None
            )
            if soulx_requested:
                if not has_reference_request:
                    raise HTTPException(
                        422,
                        "SoulX singing synthesis requires a consented dry reference asset, "
                        "matching transcript, and language.",
                    )
            if has_reference_request:
                consent = body.reference.consent if body.reference is not None else None
                reference_id = (
                    body.reference.asset_id
                    if body.reference is not None
                    else body.reference_asset_id
                )
                if soulx_requested:
                    if (
                        consent is None
                        or consent.confirmed is not True
                        or consent.statement != VOCAL_CLONE_REAL_CONSENT_STATEMENT
                    ):
                        raise HTTPException(
                            403,
                            "Real singing synthesis requires the exact consent statement: "
                            f"{VOCAL_CLONE_REAL_CONSENT_STATEMENT}",
                        )
                else:
                    if (
                        consent is None
                        or consent.confirmed is not True
                        or consent.statement != VOCAL_CLONE_CONSENT_STATEMENT
                    ):
                        raise HTTPException(
                            403,
                            "Experimental voice cloning requires the exact consent statement: "
                            f"{VOCAL_CLONE_CONSENT_STATEMENT}",
                        )
                reference = s.get(Asset, reference_id)
                if reference is None:
                    raise HTTPException(404, "Reference asset not found")
                if reference.project_id != song.project_id:
                    raise HTTPException(
                        422, "Reference asset does not belong to this project"
                    )
                if reference.kind not in {"audio", "vocal", "stem"}:
                    raise HTTPException(
                        422, "reference.asset_id must be an audio, vocal, or stem asset"
                    )
                reference_file = Path(reference.path).resolve()
                if not reference_file.is_relative_to(data_dir()):
                    raise HTTPException(
                        422, "Reference audio must resolve inside the OpenMusic data directory"
                    )
                if not reference_file.is_file():
                    raise HTTPException(404, "Reference audio not found")
                reference_path = str(reference_file)
                consent_content_sha256 = asset_content_sha256(reference_file)
                consent_recorded_at = now()
                if soulx_requested:
                    raw_transcript = (
                        body.reference_transcript
                        or (
                            body.reference.reference_transcript
                            if body.reference is not None
                            else None
                        )
                    )
                    if raw_transcript is None or not raw_transcript.strip():
                        raise HTTPException(
                            422,
                            "reference_transcript is required for SoulX singing synthesis",
                        )
                    reference_transcript = raw_transcript.strip()
                    lang_source = (
                        body.reference.reference_language
                        if body.reference is not None
                        else body.reference_language
                    )
                    try:
                        reference_language = normalize_reference_language(lang_source)
                    except ValueError as exc:
                        raise HTTPException(422, str(exc)) from exc
                    consent_statement = VOCAL_CLONE_REAL_CONSENT_STATEMENT
                    soulx_consent = SoulxConsent(
                        confirmed=True,
                        statement=VOCAL_CLONE_REAL_CONSENT_STATEMENT,
                        recorded_at=consent_recorded_at,
                    )
                    selected_backend = "soulx"
                    mock_clone_preview = False
                else:
                    consent_statement = VOCAL_CLONE_CONSENT_STATEMENT
                    mock_clone_preview = True

            if soulx_requested:
                if (
                    soulx_consent is None
                    or reference_path is None
                    or reference_transcript is None
                ):
                    raise HTTPException(
                        422,
                        "SoulX singing synthesis is missing reference, transcript, or consent",
                    )
                probe_backend = build_soulx_vocal_backend(
                    reference_audio_path=reference_path,
                    reference_transcript=reference_transcript,
                    reference_language=reference_language,
                    consent=soulx_consent,
                    allowed_root=data_dir(),
                    request=request,
                )
                soulx_health = await probe_backend.health(
                    reference_audio_path=reference_path,
                    reference_transcript=reference_transcript,
                    consent=soulx_consent,
                    allowed_root=data_dir(),
                )
                if soulx_health.status != "ok":
                    raise HTTPException(409, soulx_vocal_health_hint(soulx_health))

            active = s.exec(
                select(VocalJob).where(VocalJob.status.in_(["queued", "running"]))
            ).first()
            if active is not None:
                raise HTTPException(409, "A vocal render is already in progress")

            job_id = f"vj_{uid()}"
            vocal_request = VocalRequest(
                bpm=body.bpm,
                time_signature=body.time_signature,
                notes=body.notes,
                voice=body.voice,
                reference_asset_id=reference_id,
                reference_audio_path=reference_path,
                reference_transcript=reference_transcript,
                reference_language=reference_language,
                consent_reference_content_sha256=consent_content_sha256,
                vibrato=body.vibrato,
                vibrato_rate=body.vibrato_rate,
                gain=body.gain,
                seed=body.seed,
                per_note=body.per_note,
            )
            job = VocalJob(
                id=job_id,
                song_id=song.id,
                project_id=song.project_id,
                voice=body.voice,
                request_json=vocal_request.model_dump_json(),
                align_to_asset_id=body.align_to_asset_id,
                reference_asset_id=reference_id,
                consent_statement=consent_statement,
                consent_recorded_at=consent_recorded_at,
                consent_reference_content_sha256=consent_content_sha256,
                reference_transcript=reference_transcript,
                reference_language=reference_language,
                backend=selected_backend,
                mock_clone_preview=mock_clone_preview,
                seed=body.seed,
            )
            s.add(job)
            s.commit()
            project_id = song.project_id
        output_path = (
            data_dir()
            / "projects"
            / project_id
            / "songs"
            / song_id
            / "vocals"
            / f"{job_id}.wav"
        )
        if selected_backend == "soulx":
            backend = build_soulx_vocal_backend(
                reference_audio_path=reference_path,
                reference_transcript=reference_transcript,
                reference_language=reference_language,
                consent=soulx_consent,
                allowed_root=data_dir(),
                request=request,
            )
        else:
            backend = make_vocal_backend()
        task = asyncio.create_task(queued_vocal_job(job_id, output_path, backend))
        app.state.vocal_tasks[job_id] = task
        app.state.vocal_backends[job_id] = backend
        return {"job_id": job_id, "song_id": song_id, "status": "queued"}


@app.get("/api/vocal/jobs/{job_id}")
def vocal_job_get(job_id: str) -> dict:
    with Session(app.state.engine) as s:
        job = s.get(VocalJob, job_id)
        if job is None:
            raise HTTPException(404, "Vocal job not found")
        return vocal_job_json(job)


@app.post("/api/vocal/jobs/{job_id}/cancel")
async def vocal_job_cancel(job_id: str, request: Request) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        job = s.get(VocalJob, job_id)
        if job is None:
            raise HTTPException(404, "Vocal job not found")
        if job.status in ("succeeded", "failed", "cancelled"):
            return {"cancelling": False}
        job.cancel_requested, job.status, job.stage, job.completed_at = (
            True,
            "cancelled",
            "cancelled",
            now(),
        )
        s.add(job)
        s.commit()
    await stop_vocal_job(job_id)
    return {"cancelling": True}


SFX_LICENSE_KEYS = (
    "weights_license",
    "commercial_ok",
    "revenue_cap_usd",
    "mau_cap",
    "territory_exclusions",
    "attribution_required",
    "watermark_required",
)


def sfx_block_reason(model: dict[str, Any], settings: Settings) -> str | None:
    try:
        check_model(model, settings)
    except HTTPException as exc:
        return str(exc.detail)
    return None


@app.get("/api/sfx/models")
async def sfx_models(project_id: str | None = None) -> dict:
    settings = Settings()
    with Session(app.state.engine) as s:
        if project_id is not None:
            project = get_or_404(s, Project, project_id)
        else:
            project = s.get(Project, SFX_LIBRARY_PROJECT_ID)
        if project is not None:
            settings = Settings.model_validate_json(project.settings_json)
    selected = sfx_backend_name()
    moss_available = await moss_sfx_available()
    items = []
    for model in registry():
        if model.get("task") != "sfx":
            continue
        backend = model.get("backend")
        available = moss_available if backend == "moss" else False
        blocked_reason = sfx_block_reason(model, settings)
        item = {
            "id": model["id"],
            "name": model["name"],
            "tier": model.get("tier"),
            "version": model.get("version"),
            "backend": backend,
            "active_backend": selected,
            "mock": selected == "mock",
            "available": available,
            "generation_available": blocked_reason is None
            and (selected == "mock" or (backend == "moss" and available)),
            "allowed": blocked_reason is None,
            "blocked_reason": blocked_reason,
            "max_duration_s": model.get("max_duration_s"),
            "install_hint": (
                MOSS_SFX_INSTALL_HINT
                if backend == "moss" and not available
                else None
            ),
            "license": {key: model.get(key) for key in SFX_LICENSE_KEYS},
            "license_snapshot_incomplete": snapshot_incomplete(model),
        }
        items.append(item)
    return {"items": items, "total": len(items), "backend": selected, "mock": selected == "mock"}


@app.post("/api/sfx", status_code=201)
async def sfx_create(body: SfxCreate, request: Request) -> dict:
    assert_same_origin(request)
    async with app.state.backend_lock:
        with Session(app.state.engine) as s:
            if body.project_id is not None:
                project = get_or_404(s, Project, body.project_id)
            else:
                project = s.get(Project, SFX_LIBRARY_PROJECT_ID)
            model = require_sfx_model(body.model_id)
            settings = (
                Settings.model_validate_json(project.settings_json)
                if project is not None
                else Settings()
            )
            check_model(model, settings)
            selected = sfx_backend_name()
            if body.backend == "mock":
                selected = "mock"
            if selected == "moss" and model.get("backend") != "moss":
                raise HTTPException(
                    409,
                    f"Model '{body.model_id}' has no MOSS backend integration in this release",
                )
            if project is None:
                project = sfx_project_for(s, None)
            job_id = uid()
            output_path = (
                data_dir() / "projects" / project.id / "sfx" / job_id / "output.wav"
            )
            backend = make_sfx_backend(selected, output_path)
            if selected == "moss" and not await backend.is_available():
                raise HTTPException(409, MOSS_SFX_INSTALL_HINT)
            sfx_request = SfxRequest(
                prompt=body.prompt,
                duration_s=body.duration_s,
                seed=body.seed,
                variants=body.variants,
                steps=body.steps,
                cfg_scale=body.cfg_scale,
            )
            job = SfxJob(
                id=job_id,
                project_id=project.id,
                model_id=body.model_id,
                prompt=body.prompt,
                duration_s=body.duration_s,
                variants=body.variants,
                backend=backend.name,
                mock=backend.name == "mock",
                request_json=sfx_request.model_dump_json(),
                seed=body.seed,
            )
            s.add(job)
            s.commit()
        task = asyncio.create_task(queued_sfx_job(job_id, output_path, backend))
        app.state.sfx_tasks[job_id] = task
        app.state.sfx_backends[job_id] = backend
        return {"job_id": job_id}


@app.get("/api/sfx")
def sfx_library(
    project_id: str | None = None,
    model: str | None = None,
    q: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    since_bound = parse_date_bound(since, end=False) if since else None
    until_bound = parse_date_bound(until, end=True) if until else None
    with Session(app.state.engine) as s:
        if project_id is not None:
            get_or_404(s, Project, project_id)
        statement = select(Asset).where(Asset.kind == "sfx")
        if project_id is not None:
            statement = statement.where(Asset.project_id == project_id)
        assets = s.exec(statement.order_by(Asset.created_at.desc())).all()

    needle = q.casefold() if q else None
    items = []
    for asset in assets:
        try:
            metadata = json.loads(asset.metadata_json)
        except ValueError:
            metadata = {}
        asset_model = metadata.get("model")
        if model is not None and asset_model != model:
            continue
        if needle:
            haystack = f"{metadata.get('prompt', '')}\n{asset_model or ''}".casefold()
            if needle not in haystack:
                continue
        created = asset.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if since_bound is not None and created < since_bound:
            continue
        if until_bound is not None and created > until_bound:
            continue
        items.append(asset_json(asset))
    return {"items": items, "total": len(items)}


@app.get("/api/sfx/jobs/{job_id}")
def sfx_job_get(job_id: str) -> dict:
    with Session(app.state.engine) as s:
        job = s.get(SfxJob, job_id)
        if job is None:
            raise HTTPException(404, "SFX job not found")
        return sfx_job_json(job)


@app.post("/api/sfx/jobs/{job_id}/cancel")
async def sfx_job_cancel(job_id: str, request: Request) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        job = s.get(SfxJob, job_id)
        if job is None:
            raise HTTPException(404, "SFX job not found")
        if job.status in ("succeeded", "failed", "cancelled"):
            return {"cancelling": False}
        job.cancel_requested, job.status, job.stage, job.completed_at = (
            True,
            "cancelled",
            "cancelled",
            now(),
        )
        s.add(job)
        s.commit()
    await stop_sfx_job(job_id)
    return {"cancelling": True}


@app.delete("/api/sfx/{asset_id}")
def sfx_asset_delete(asset_id: str, request: Request) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        asset = get_or_404(s, Asset, asset_id)
        if asset.kind != "sfx":
            raise HTTPException(422, "Only SFX assets can be deleted here")
        remove_asset_file(asset)
        for job in s.exec(select(SfxJob).where(SfxJob.project_id == asset.project_id)):
            ids = sfx_job_asset_ids(job)
            if asset_id not in ids:
                continue
            ids = [value for value in ids if value != asset_id]
            job.output_json = json.dumps(
                {"asset_id": ids[0] if ids else None, "asset_ids": ids}
            )
            s.add(job)
        s.delete(asset)
        s.commit()
        return {"deleted": True}


def tts_voice_payload(
    *,
    backend: str,
    mock: bool,
    items: list[dict[str, Any]],
    available: bool,
    status: str,
    busy: bool = False,
    install_hint: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    return {
        "items": items,
        "total": len(items),
        "backend": backend,
        "mock": mock,
        "model": DEFAULT_TTS_MODEL_ID,
        "available": available,
        "status": status,
        "busy": busy,
        "install_hint": install_hint,
        "detail": detail,
        # The explicit per-request `backend: "mock"` preview needs labeled voice
        # ids even while Kokoro is selected but unavailable (no dead end).
        "mock_voices": [dict(voice) for voice in MOCK_TTS_VOICES],
    }


@app.get("/api/tts/voices")
async def tts_voices() -> dict:
    selected = tts_backend_name()
    if selected == "mock":
        return tts_voice_payload(
            backend="mock",
            mock=True,
            items=[dict(voice) for voice in MOCK_TTS_VOICES],
            available=True,
            status="ok",
        )
    probe_path = data_dir() / "tts-health-probe.wav"
    try:
        backend = make_tts_backend("kokoro", probe_path)
    except ValueError as exc:
        return tts_voice_payload(
            backend="kokoro",
            mock=False,
            items=[],
            available=False,
            status="error",
            install_hint=KOKORO_TTS_INSTALL_HINT,
            detail=f"Kokoro TTS configuration error: {exc}",
        )
    health = await backend.health()
    if health.status == "ok":
        items = kokoro_voice_items(health.voices)
        return tts_voice_payload(
            backend="kokoro",
            mock=False,
            items=items,
            available=True,
            status="ok",
            busy=health.busy,
        )
    return tts_voice_payload(
        backend="kokoro",
        mock=False,
        items=[],
        available=False,
        status=health.status,
        busy=health.busy,
        install_hint=tts_health_hint(health),
        detail=health.detail,
    )


@app.post("/api/tts", status_code=201)
async def tts_create(body: TtsCreate, request: Request) -> dict:
    assert_same_origin(request)
    async with app.state.backend_lock:
        with Session(app.state.engine) as s:
            if body.project_id is not None:
                project = get_or_404(s, Project, body.project_id)
            else:
                project = s.get(Project, TTS_LIBRARY_PROJECT_ID)
            model = require_tts_model(body.model_id)
            settings = (
                Settings.model_validate_json(project.settings_json)
                if project is not None
                else Settings()
            )
            check_model(model, settings)
            if model.get("backend") != "kokoro":
                raise HTTPException(
                    409,
                    f"Model '{body.model_id}' is not integrated with any TTS backend "
                    "in this release",
                )
            selected = tts_backend_name()
            if body.backend == "mock":
                selected = "mock"
            if project is None:
                project = tts_project_for(s, None)
            job_id = uid()
            output_path = (
                data_dir() / "projects" / project.id / "tts" / job_id / "output.wav"
            )
            try:
                backend = make_tts_backend(selected, output_path)
            except ValueError as exc:
                raise HTTPException(
                    409, f"Kokoro TTS configuration error: {exc}"
                ) from exc
            if selected == "kokoro":
                health = await backend.health()
                if health.status != "ok":
                    raise HTTPException(409, tts_health_hint(health))
                voice_ids = {
                    str(item["id"]) for item in kokoro_voice_items(health.voices)
                }
                if body.voice not in voice_ids:
                    raise HTTPException(
                        422, f"Unknown Kokoro TTS voice '{body.voice}'"
                    )
            elif not mock_tts_voice_allowed(
                body.voice, explicit_override=body.backend == "mock"
            ):
                raise HTTPException(
                    422, f"Unknown mock TTS voice '{body.voice}'"
                )
            tts_request = TtsRequest(
                text=body.text,
                voice=body.voice,
                speed=body.speed,
            )
            job = TtsJob(
                id=job_id,
                project_id=project.id,
                model_id=body.model_id,
                voice=body.voice,
                text=body.text,
                speed=body.speed,
                backend=backend.name,
                mock=backend.name == "mock",
                mock_speech=backend.name == "mock",
                request_json=tts_request.model_dump_json(),
            )
            s.add(job)
            s.commit()
        task = asyncio.create_task(queued_tts_job(job_id, output_path, backend))
        app.state.tts_tasks[job_id] = task
        app.state.tts_backends[job_id] = backend
        return {"job_id": job_id}


@app.get("/api/tts/jobs/{job_id}")
def tts_job_get(job_id: str) -> dict:
    with Session(app.state.engine) as s:
        job = s.get(TtsJob, job_id)
        if job is None:
            raise HTTPException(404, "TTS job not found")
        return tts_job_json(job)


@app.post("/api/tts/jobs/{job_id}/cancel")
async def tts_job_cancel(job_id: str, request: Request) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        job = s.get(TtsJob, job_id)
        if job is None:
            raise HTTPException(404, "TTS job not found")
        if job.status in ("succeeded", "failed", "cancelled"):
            return {"cancelling": False}
        job.cancel_requested, job.status, job.stage, job.completed_at = (
            True,
            "cancelled",
            "cancelled",
            now(),
        )
        s.add(job)
        s.commit()
    await stop_tts_job(job_id)
    return {"cancelling": True}


@app.post("/api/tts/clone-preview", status_code=201)
async def tts_clone_preview(body: TtsClonePreviewCreate, request: Request) -> dict:
    assert_same_origin(request)
    async with app.state.backend_lock:
        with Session(app.state.engine) as s:
            if body.project_id is not None:
                project = get_or_404(s, Project, body.project_id)
            else:
                project = s.get(Project, TTS_LIBRARY_PROJECT_ID)
            model = require_tts_model(DEFAULT_TTS_MODEL_ID)
            settings = (
                Settings.model_validate_json(project.settings_json)
                if project is not None
                else Settings()
            )
            check_model(model, settings)
            if project is None:
                project = tts_project_for(s, None)

            consent = body.reference.consent
            if (
                consent is None
                or consent.confirmed is not True
                or consent.statement != VOCAL_CLONE_CONSENT_STATEMENT
            ):
                raise HTTPException(
                    403,
                    "Experimental voice cloning requires the exact consent statement: "
                    f"{VOCAL_CLONE_CONSENT_STATEMENT}",
                )

            reference = s.get(Asset, body.reference.asset_id)
            if reference is None:
                raise HTTPException(404, "Reference asset not found")
            if reference.kind not in {"audio", "vocal", "stem", "speech"}:
                raise HTTPException(
                    422,
                    "reference.asset_id must be an audio, vocal, stem, or speech asset",
                )
            reference_file = Path(reference.path).resolve()
            if not reference_file.is_relative_to(data_dir()):
                raise HTTPException(
                    422,
                    "Reference audio must resolve inside the OpenMusic data directory",
                )
            if not reference_file.is_file():
                raise HTTPException(404, "Reference audio not found")
            try:
                with reference_file.open("rb") as handle:
                    reference_bytes = handle.read(65536)
            except OSError as exc:
                raise HTTPException(
                    422, f"Reference audio could not be read: {exc}"
                ) from exc
            reference_seed = int.from_bytes(
                hashlib.sha256(reference_bytes).digest()[:4], "big"
            )
            job_id = uid()
            tts_request = TtsRequest(
                text=body.text,
                voice=MOCK_CLONE_PREVIEW_VOICE,
                speed=1.0,
                reference_asset_id=reference.id,
                reference_seed=reference_seed,
                mock_clone_preview=True,
            )
            if body.backend != "mock":
                # Honest 409 path: store the accepted consent with the audit job,
                # then refuse because no cloning backend is integrated.
                s.add(
                    TtsJob(
                        id=job_id,
                        project_id=project.id,
                        status="failed",
                        stage="failed",
                        model_id=DEFAULT_TTS_MODEL_ID,
                        voice=MOCK_CLONE_PREVIEW_VOICE,
                        text=body.text,
                        speed=1.0,
                        backend="none",
                        mock=False,
                        mock_speech=False,
                        mock_clone_preview=False,
                        reference_asset_id=reference.id,
                        consent_statement=VOCAL_CLONE_CONSENT_STATEMENT,
                        consent_recorded_at=now(),
                        request_json=tts_request.model_dump_json(),
                        error=TTS_CLONE_UNAVAILABLE_MESSAGE,
                        completed_at=now(),
                    )
                )
                s.commit()
                raise HTTPException(409, TTS_CLONE_UNAVAILABLE_MESSAGE)
            output_path = (
                data_dir() / "projects" / project.id / "tts" / job_id / "output.wav"
            )
            backend = make_tts_backend("mock", output_path)
            job = TtsJob(
                id=job_id,
                project_id=project.id,
                model_id=DEFAULT_TTS_MODEL_ID,
                voice=MOCK_CLONE_PREVIEW_VOICE,
                text=body.text,
                speed=1.0,
                backend=backend.name,
                mock=True,
                mock_speech=True,
                mock_clone_preview=True,
                reference_asset_id=reference.id,
                consent_statement=VOCAL_CLONE_CONSENT_STATEMENT,
                consent_recorded_at=now(),
                request_json=tts_request.model_dump_json(),
            )
            s.add(job)
            s.commit()
        task = asyncio.create_task(queued_tts_job(job_id, output_path, backend))
        app.state.tts_tasks[job_id] = task
        app.state.tts_backends[job_id] = backend
        return {"job_id": job_id}


@app.delete("/api/tts/{asset_id}")
def tts_asset_delete(asset_id: str, request: Request) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        asset = get_or_404(s, Asset, asset_id)
        if asset.kind != "speech":
            raise HTTPException(422, "Only speech assets can be deleted here")
        remove_asset_file(asset)
        for job in s.exec(select(TtsJob).where(TtsJob.project_id == asset.project_id)):
            ids = tts_job_asset_ids(job)
            if asset_id not in ids:
                continue
            ids = [value for value in ids if value != asset_id]
            payload = json.loads(job.output_json) if job.output_json else {}
            if not isinstance(payload, dict):
                payload = {}
            payload["asset_id"] = ids[0] if ids else None
            payload["asset_ids"] = ids
            job.output_json = json.dumps(payload)
            s.add(job)
        s.delete(asset)
        s.commit()
        return {"deleted": True}


@app.post("/api/video/uploads", status_code=201)
async def video_upload(request: Request) -> dict:
    assert_same_origin(request)
    require_video_ffmpeg()
    limits = VideoLimits(
        image_bytes=VIDEO_IMAGE_MAX_BYTES,
        footage_bytes=VIDEO_FOOTAGE_MAX_BYTES,
        max_images=VIDEO_MAX_IMAGES,
        max_footage=VIDEO_MAX_FOOTAGE,
    )
    tmp_dir = (data_dir() / "video" / "uploads" / uid()).resolve()
    if not tmp_dir.is_relative_to(data_dir()):
        raise HTTPException(500, "Upload staging path is outside the data directory")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        try:
            fields, files = await read_video_multipart(request, tmp_dir, limits)
        except VideoUploadError as exc:
            raise HTTPException(422, str(exc)) from exc
        project_id = (
            fields.get("project_id") or request.query_params.get("project_id") or ""
        ).strip()
        if not project_id:
            raise HTTPException(422, "project_id is required")
        if not files:
            raise HTTPException(422, "No files were uploaded")
        with Session(app.state.engine) as session:
            project = get_or_404(session, Project, project_id)
            existing = session.exec(
                select(Asset).where(
                    Asset.project_id == project.id,
                    Asset.kind.in_(["image", "footage"]),
                )
            ).all()
            image_count = sum(1 for asset in existing if asset.kind == "image")
            footage_count = sum(1 for asset in existing if asset.kind == "footage")
            new_images = sum(1 for upload in files if upload.kind == "image")
            new_footage = sum(1 for upload in files if upload.kind == "footage")
            if image_count + new_images > limits.max_images:
                raise HTTPException(
                    422, f"A project can have at most {limits.max_images} images"
                )
            if footage_count + new_footage > limits.max_footage:
                raise HTTPException(
                    422, f"A project can have at most {limits.max_footage} footage clips"
                )
            media_dir = data_dir() / "projects" / project.id / "video" / "media"
            media_dir.mkdir(parents=True, exist_ok=True)
            moved: list[Path] = []
            created: list[Asset] = []
            try:
                for upload in files:
                    asset_id = uid()
                    extension = media_extension(upload.mime)
                    if extension is None:
                        raise HTTPException(422, "Unsupported video media type")
                    target = media_dir / f"{asset_id}{extension}"
                    os.replace(upload.path, target)
                    moved.append(target)
                    asset = Asset(
                        id=asset_id,
                        project_id=project.id,
                        song_id=None,
                        generation_id=None,
                        kind=upload.kind,
                        path=str(target),
                        mime=upload.mime,
                        metadata_json=json.dumps(
                            {
                                "uploaded": True,
                                "media": upload.kind,
                                "original_filename": upload.filename[:255],
                                "size_bytes": upload.size,
                                "mime_declared": upload.mime,
                            }
                        ),
                    )
                    session.add(asset)
                    created.append(asset)
                session.flush()
                items = [asset_json(asset) for asset in created]
                asset_ids = [asset.id for asset in created]
                session.commit()
            except Exception:
                for path in moved:
                    path.unlink(missing_ok=True)
                raise
        return {
            "items": items,
            "total": len(items),
            "asset_id": asset_ids[0] if asset_ids else None,
            "asset_ids": asset_ids,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.get("/api/video/media")
def video_media(project_id: str = Query(min_length=1)) -> dict:
    require_video_ffmpeg()
    with Session(app.state.engine) as s:
        project = get_or_404(s, Project, project_id)
        assets = s.exec(
            select(Asset)
            .where(
                Asset.project_id == project.id,
                Asset.kind.in_(["image", "footage"]),
            )
            .order_by(Asset.created_at)
        ).all()
        items = [asset_json(asset) for asset in assets]
    return {"items": items, "total": len(items)}


@app.delete("/api/video/media/{asset_id}")
def video_media_delete(asset_id: str, request: Request) -> dict:
    assert_same_origin(request)
    require_video_ffmpeg()
    with Session(app.state.engine) as s:
        asset = get_or_404(s, Asset, asset_id)
        if asset.kind not in {"image", "footage"}:
            raise HTTPException(422, "Only uploaded images or footage can be deleted here")
        remove_asset_file(asset)
        s.delete(asset)
        s.commit()
        return {"deleted": True}


@app.post("/api/video", status_code=201)
async def video_create(body: VideoComposeCreate, request: Request) -> dict:
    assert_same_origin(request)
    executable, source = require_video_ffmpeg()
    with Session(app.state.engine) as s:
        project = get_or_404(s, Project, body.project_id)
        resolve_video_composition(s, body, project)
        job = VideoJob(
            project_id=project.id,
            title=body.title,
            request_json=body.model_dump_json(),
            ffmpeg_path=executable,
            ffmpeg_source=source,
            stages_json=json.dumps(["queued"]),
        )
        s.add(job)
        s.commit()
        s.refresh(job)
        job_id = job.id
    task = asyncio.create_task(queued_video_job(job_id))
    app.state.video_tasks[job_id] = task
    return {"job_id": job_id}


@app.get("/api/video/jobs/{job_id}")
def video_job_get(job_id: str) -> dict:
    require_video_ffmpeg()
    with Session(app.state.engine) as s:
        job = s.get(VideoJob, job_id)
        if job is None:
            raise HTTPException(404, "Video job not found")
        return video_job_json(job)


@app.post("/api/video/jobs/{job_id}/cancel")
async def video_job_cancel(job_id: str, request: Request) -> dict:
    assert_same_origin(request)
    require_video_ffmpeg()
    with Session(app.state.engine) as s:
        job = s.get(VideoJob, job_id)
        if job is None:
            raise HTTPException(404, "Video job not found")
        if job.status in ("succeeded", "failed", "cancelled"):
            return {"cancelling": False}
        job.cancel_requested = True
        job.status = "cancelled"
        set_video_stage(job, "cancelled", job.progress)
        job.completed_at = now()
        job.error = "Video render was cancelled"
        s.add(job)
        s.commit()
    await stop_video_job(job_id)
    return {"cancelling": True}


@app.post("/api/projects", status_code=201)
def create_project(body: ProjectCreate) -> dict:
    with Session(app.state.engine) as s:
        p = Project(name=body.name, settings_json=body.settings.model_dump_json())
        s.add(p)
        s.commit()
        s.refresh(p)
        return project_json(p)


@app.get("/api/projects")
def projects() -> dict:
    with Session(app.state.engine) as s:
        items = [project_json(p) for p in s.exec(select(Project)).all()]
        return {"items": items, "total": len(items)}


@app.get("/api/projects/{project_id}")
def project_get(project_id: str) -> dict:
    with Session(app.state.engine) as s:
        return project_json(get_or_404(s, Project, project_id))


@app.patch("/api/projects/{project_id}")
def project_patch(project_id: str, body: ProjectPatch) -> dict:
    with Session(app.state.engine) as s:
        p = get_or_404(s, Project, project_id)
        if body.name is not None:
            p.name = body.name
        if body.settings is not None:
            current = json.loads(p.settings_json)
            current.update(body.settings.model_dump(exclude_unset=True))
            p.settings_json = Settings.model_validate(current).model_dump_json()
        p.updated_at = now()
        s.add(p)
        s.commit()
        s.refresh(p)
        return project_json(p)


async def stop_generation(generation: Generation) -> None:
    pair = app.state.jobs.get(generation.id)
    if pair:
        await pair[1].cancel()
        if generation.status == "queued":
            pair[0].cancel()
        await asyncio.gather(pair[0], return_exceptions=True)


def newest_audio_asset(session: Session, song_id: str) -> Asset | None:
    return session.exec(
        select(Asset)
        .where(Asset.song_id == song_id, Asset.kind == "audio")
        .order_by(Asset.created_at.desc())
    ).first()


def audio_asset_file(asset: Asset, message: str = "File not found") -> Path:
    path = safe_path(asset.path)
    if not path.is_file():
        raise HTTPException(404, message)
    return path


def remove_asset_file(asset: Asset) -> None:
    path = Path(asset.path).resolve()
    if not path.is_relative_to(data_dir()):
        return
    parent = path.parent
    path.unlink(missing_ok=True)
    sidecar = path.with_suffix(".json")
    if sidecar.is_file() and sidecar.resolve().is_relative_to(data_dir()):
        sidecar.unlink(missing_ok=True)
    if asset.kind == "export":
        notice = parent / "NOTICE.txt"
        remaining = [
            item for item in parent.iterdir() if item.is_file() and item.name != "NOTICE.txt"
        ]
        if notice.is_file() and not remaining:
            notice.unlink(missing_ok=True)
    try:
        parent.rmdir()
    except OSError:
        pass


def repaint_source(session: Session, song: Song, asset_id: str | None) -> Asset:
    if asset_id is None:
        asset = newest_audio_asset(session, song.id)
        if asset is None:
            raise HTTPException(
                409, "The song has no audio to repaint yet. Generate a version first."
            )
        return asset
    asset = get_or_404(session, Asset, asset_id)
    if asset.kind != "audio" or asset.song_id != song.id:
        raise HTTPException(404, "Source audio not found")
    return asset


def source_duration(asset: Asset) -> float:
    if asset.duration_s is None:
        raise HTTPException(409, "Source audio has no known duration")
    return asset.duration_s


def song_edit_request(
    song: Song,
    selected: str,
    *,
    prompt: str | None,
    duration_s: float,
    task: Literal["repaint", "extend", "cover"],
    reference_audio_path: Path,
    **extra: Any,
) -> MusicRequest:
    return MusicRequest(
        prompt=prompt or song.prompt,
        lyrics=song.lyrics,
        duration_s=max(1, round(duration_s)),
        task=task,
        variants=1,
        model=backend_model(song, selected),
        reference_audio_path=str(reference_audio_path),
        **extra,
    )


def delete_song_records(s: Session, song: Song) -> None:
    for generation in s.exec(select(Generation).where(Generation.song_id == song.id)).all():
        s.delete(generation)
    for asset in s.exec(select(Asset).where(Asset.song_id == song.id)).all():
        s.delete(asset)
    for vocal_job in s.exec(select(VocalJob).where(VocalJob.song_id == song.id)).all():
        s.delete(vocal_job)
    folder = data_dir() / "projects" / song.project_id / "songs" / song.id
    if folder.resolve().is_relative_to(data_dir()):
        shutil.rmtree(folder, ignore_errors=True)
    s.delete(song)


async def stop_song_vocal_jobs(session: Session, song_id: str) -> None:
    for job in session.exec(
        select(VocalJob).where(
            VocalJob.song_id == song_id, VocalJob.status.in_(["queued", "running"])
        )
    ).all():
        await stop_vocal_job(job.id)


@app.delete("/api/projects/{project_id}")
async def project_delete(project_id: str) -> dict:
    with Session(app.state.engine) as s:
        p = get_or_404(s, Project, project_id)
        songs_to_delete = s.exec(select(Song).where(Song.project_id == p.id)).all()
        for song in songs_to_delete:
            for generation in s.exec(select(Generation).where(Generation.song_id == song.id)).all():
                await stop_generation(generation)
            await stop_song_vocal_jobs(s, song.id)
        for sfx_job in s.exec(
            select(SfxJob).where(
                SfxJob.project_id == p.id, SfxJob.status.in_(["queued", "running"])
            )
        ).all():
            await stop_sfx_job(sfx_job.id)
        for tts_job in s.exec(
            select(TtsJob).where(
                TtsJob.project_id == p.id, TtsJob.status.in_(["queued", "running"])
            )
        ).all():
            await stop_tts_job(tts_job.id)
        for video_job in s.exec(
            select(VideoJob).where(
                VideoJob.project_id == p.id,
                VideoJob.status.in_(["queued", "running"]),
            )
        ).all():
            await stop_video_job(video_job.id)
        for song in songs_to_delete:
            delete_song_records(s, song)
        for asset in s.exec(select(Asset).where(Asset.project_id == p.id)).all():
            remove_asset_file(asset)
            s.delete(asset)
        for sfx_job in s.exec(select(SfxJob).where(SfxJob.project_id == p.id)).all():
            s.delete(sfx_job)
        for tts_job in s.exec(select(TtsJob).where(TtsJob.project_id == p.id)).all():
            s.delete(tts_job)
        for video_job in s.exec(select(VideoJob).where(VideoJob.project_id == p.id)).all():
            s.delete(video_job)
        sfx_folder = data_dir() / "projects" / p.id / "sfx"
        if sfx_folder.resolve().is_relative_to(data_dir()):
            shutil.rmtree(sfx_folder, ignore_errors=True)
        tts_folder = data_dir() / "projects" / p.id / "tts"
        if tts_folder.resolve().is_relative_to(data_dir()):
            shutil.rmtree(tts_folder, ignore_errors=True)
        video_folder = data_dir() / "projects" / p.id / "video"
        if video_folder.resolve().is_relative_to(data_dir()):
            shutil.rmtree(video_folder, ignore_errors=True)
        s.delete(p)
        s.commit()
        return {"deleted": True}


@app.post("/api/songs", status_code=201)
async def create_song(body: SongCreate, request: Request) -> dict:
    assert_same_origin(request)
    async with app.state.backend_lock:
        selected = music_backend()
        with Session(app.state.engine) as s:
            p = get_or_404(s, Project, body.project_id)
            model = require_music_model(body.model_id)
            settings = Settings.model_validate_json(p.settings_json)
            check_model(model, settings)
            check_license_acceptance(s, model, body.project_id)
            await ensure_backend(body.model_id, body.params, selected)
            warnings = []
            if not model.get("commercial_ok", False):
                warnings.append(
                    model.get("restriction") or "Non-commercial use only; review the license."
                )
            song = Song(**body.model_dump(exclude={"params", "reference_asset_id"}))
            s.add(song)
            s.commit()
            s.refresh(song)
            job = enqueue(
                s,
                song,
                body.params,
                selected,
                reference_asset_id=body.reference_asset_id,
            )
            return {
                "song": song.model_dump(),
                "generation": job.model_dump(),
                "warnings": warnings,
            }


@app.get("/api/songs")
def songs(
    project_id: str = Query(...),
    model: str | None = None,
    instrumental: bool | None = None,
    favorite: bool | None = None,
    q: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    since_bound = parse_date_bound(since, end=False) if since else None
    until_bound = parse_date_bound(until, end=True) if until else None
    with Session(app.state.engine) as s:
        get_or_404(s, Project, project_id)
        items = s.exec(select(Song).where(Song.project_id == project_id)).all()
        favorite_ids = set(
            s.exec(select(Generation.song_id).where(Generation.favorite.is_(True))).all()
        )

    needle = q.casefold() if q else None

    def matches(song: Song) -> bool:
        if model is not None and song.model_id != model:
            return False
        if instrumental is not None and song.instrumental != instrumental:
            return False
        if favorite is not None and (song.id in favorite_ids) != favorite:
            return False
        if needle and needle not in f"{song.title}\n{song.prompt}".casefold():
            return False
        created = song.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if since_bound is not None and created < since_bound:
            return False
        if until_bound is not None and created > until_bound:
            return False
        return True

    filtered = [song for song in items if matches(song)]
    return {"items": filtered, "total": len(filtered)}


@app.get("/api/songs/{song_id}")
def song_get(song_id: str) -> dict:
    with Session(app.state.engine) as s:
        song = get_or_404(s, Song, song_id)
        versions = s.exec(select(Generation).where(Generation.song_id == song_id)).all()
        assets = s.exec(select(Asset).where(Asset.song_id == song_id)).all()
        vocal_jobs = s.exec(
            select(VocalJob)
            .where(VocalJob.song_id == song_id)
            .order_by(VocalJob.created_at.desc())
        ).all()
        return {
            **song.model_dump(),
            "versions": versions,
            "assets": [asset_json(a) for a in assets],
            "vocal_jobs": [vocal_job_json(job) for job in vocal_jobs],
        }


@app.patch("/api/songs/{song_id}")
def song_patch(song_id: str, body: SongPatch) -> dict:
    with Session(app.state.engine) as s:
        song = get_or_404(s, Song, song_id)
        for key, value in body.model_dump(exclude_unset=True).items():
            if value is None and key != "lyrics":
                raise HTTPException(422, f"{key} cannot be null")
            setattr(song, key, value)
        song.updated_at = now()
        s.add(song)
        s.commit()
        s.refresh(song)
        return song.model_dump()


@app.delete("/api/songs/{song_id}")
async def song_delete(song_id: str) -> dict:
    with Session(app.state.engine) as s:
        song = get_or_404(s, Song, song_id)
        for generation in s.exec(select(Generation).where(Generation.song_id == song.id)).all():
            await stop_generation(generation)
        await stop_song_vocal_jobs(s, song.id)
        delete_song_records(s, song)
        s.commit()
        return {"deleted": True}


@app.post("/api/songs/{song_id}/versions", status_code=201)
async def create_version(song_id: str, body: VersionCreate) -> dict:
    async with app.state.backend_lock:
        selected = music_backend()
        with Session(app.state.engine) as s:
            song = get_or_404(s, Song, song_id)
            gate_song(s, song)
            await ensure_backend(song.model_id, body.params, selected)
            return enqueue(s, song, body.params, selected).model_dump()


@app.post("/api/songs/{song_id}/repaint", status_code=201)
async def song_repaint(song_id: str, body: RepaintCreate, request: Request) -> dict:
    assert_same_origin(request)
    async with app.state.backend_lock:
        selected = music_backend()
        with Session(app.state.engine) as s:
            song = get_or_404(s, Song, song_id)
            source = repaint_source(s, song, body.source_asset_id)
            duration = source_duration(source)
            if not body.start_s < body.end_s:
                raise HTTPException(422, "start_s must be less than end_s")
            if body.end_s > duration:
                raise HTTPException(422, "end_s exceeds the source duration")
            path = audio_asset_file(source, "Source audio not found")
            gate_song(s, song)
            await ensure_backend(song.model_id, None, selected)
            job = start_generation(
                s,
                song,
                song_edit_request(
                    song,
                    selected,
                    prompt=body.prompt,
                    duration_s=duration,
                    task="repaint",
                    reference_audio_path=path,
                    repaint_start_s=body.start_s,
                    repaint_end_s=body.end_s,
                ),
                selected,
            )
            return job.model_dump()


@app.post("/api/songs/{song_id}/extend", status_code=201)
async def song_extend(song_id: str, body: ExtendCreate, request: Request) -> dict:
    assert_same_origin(request)
    async with app.state.backend_lock:
        selected = music_backend()
        with Session(app.state.engine) as s:
            song = get_or_404(s, Song, song_id)
            if selected == "acestep":
                checkpoint = checkpoint_for(song.model_id)
                if not checkpoint or not checkpoint.lower().endswith("-base"):
                    raise HTTPException(409, EXTEND_UNSUPPORTED_MESSAGE)
            source = newest_audio_asset(s, song.id)
            if source is None:
                raise HTTPException(
                    409, "The song has no audio to extend yet. Generate a version first."
                )
            duration = source_duration(source)
            path = audio_asset_file(source, "Source audio not found")
            gate_song(s, song)
            await ensure_backend(song.model_id, None, selected)
            job = start_generation(
                s,
                song,
                song_edit_request(
                    song,
                    selected,
                    prompt=body.prompt,
                    duration_s=duration + body.extra_s,
                    task="extend",
                    reference_audio_path=path,
                    extend_by_s=body.extra_s,
                ),
                selected,
            )
            return job.model_dump()


@app.post("/api/songs/{song_id}/cover", status_code=201)
async def song_cover(song_id: str, body: CoverCreate, request: Request) -> dict:
    assert_same_origin(request)
    async with app.state.backend_lock:
        selected = music_backend()
        with Session(app.state.engine) as s:
            song = get_or_404(s, Song, song_id)
            reference = get_or_404(s, Asset, body.reference_asset_id)
            if reference.kind != "audio":
                raise HTTPException(422, "Reference must be an audio asset")
            path = audio_asset_file(reference, "Reference audio not found")
            duration = reference.duration_s or 30.0
            gate_song(s, song)
            await ensure_backend(song.model_id, None, selected)
            job = start_generation(
                s,
                song,
                song_edit_request(
                    song,
                    selected,
                    prompt=body.prompt,
                    duration_s=duration,
                    task="cover",
                    reference_audio_path=path,
                    reference_asset_id=reference.id,
                    audio_cover_strength=body.cover_strength,
                ),
                selected,
            )
            s.refresh(job)
            return job.model_dump()


@app.patch("/api/generations/{generation_id}")
def generation_patch(
    generation_id: str, body: GenerationPatch, request: Request
) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        job = get_or_404(s, Generation, generation_id)
        fields = body.model_fields_set
        if "label" in fields:
            job.label = body.label
        if "favorite" in fields:
            if body.favorite is None:
                raise HTTPException(422, "favorite cannot be null")
            job.favorite = body.favorite
        s.add(job)
        s.commit()
        s.refresh(job)
        return job.model_dump()


@app.delete("/api/generations/{generation_id}")
async def generation_delete(generation_id: str, request: Request) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        job = get_or_404(s, Generation, generation_id)
        if job.status in ("queued", "running"):
            await stop_generation(job)
        removed_asset_ids: list[str] = []
        for asset in s.exec(select(Asset).where(Asset.generation_id == generation_id)).all():
            removed_asset_ids.append(asset.id)
            remove_asset_file(asset)
            s.delete(asset)
        if removed_asset_ids:
            for vocal_job in s.exec(
                select(VocalJob).where(VocalJob.asset_id.in_(removed_asset_ids))
            ).all():
                if vocal_job.status == "succeeded":
                    vocal_job.status = "failed"
                    vocal_job.stage = "failed"
                    vocal_job.error = "Vocal asset was removed with its linked generation"
                    vocal_job.asset_id = None
                    vocal_job.completed_at = now()
                    s.add(vocal_job)
        s.delete(job)
        s.commit()
    return {"deleted": True}


@app.get("/api/generations/{generation_id}")
def generation_get(generation_id: str) -> dict:
    with Session(app.state.engine) as s:
        return get_or_404(s, Generation, generation_id).model_dump()


@app.post("/api/generations/{generation_id}/cancel")
async def generation_cancel(generation_id: str, request: Request) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        job = get_or_404(s, Generation, generation_id)
        if job.status in ("succeeded", "failed", "cancelled"):
            return {"cancelling": False}
        was_queued = job.status == "queued"
        job.cancel_requested, job.status, job.stage, job.completed_at = (
            True,
            "cancelled",
            "cancelled",
            now(),
        )
        s.add(job)
        s.commit()
    pair = app.state.jobs.get(generation_id)
    if pair:
        await pair[1].cancel()
        if was_queued:
            pair[0].cancel()
    return {"cancelling": True}


@app.get("/api/generations/{generation_id}/events")
async def generation_events(generation_id: str) -> StreamingResponse:
    with Session(app.state.engine) as s:
        get_or_404(s, Generation, generation_id)

    async def stream():
        previous = None
        while True:
            with Session(app.state.engine) as s:
                job = s.get(Generation, generation_id)
                if job is None:
                    yield 'event: error\ndata: {"error":"Generation deleted"}\n\n'
                    return
                data = {"status": job.status, "progress": job.progress, "stage": job.stage}
                if job.status == "succeeded":
                    data.update({"generation_id": job.id, **json.loads(job.output_json or "{}")})
                if job.error:
                    data["error"] = job.error
                terminal = job.status in ("succeeded", "failed", "cancelled")
                event = "done" if job.status == "succeeded" else "error" if terminal else "progress"
                encoded = json.dumps(data)
            if encoded != previous:
                yield f"event: {event}\ndata: {encoded}\n\n"
                previous = encoded
            if terminal:
                return
            await asyncio.sleep(0.2)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/assets/{asset_id}")
def asset_get(asset_id: str) -> dict:
    with Session(app.state.engine) as s:
        return asset_json(get_or_404(s, Asset, asset_id))


@app.get("/api/assets/{asset_id}/file")
def asset_file(asset_id: str) -> FileResponse:
    with Session(app.state.engine) as s:
        asset = get_or_404(s, Asset, asset_id)
        path = safe_path(asset.path)
        if not path.is_file():
            raise HTTPException(404, "File not found")
        return FileResponse(path, media_type=asset.mime)


def write_export_audio(source: Path, target: Path, fmt: str) -> None:
    executable = ffmpeg_executable()
    if fmt != "wav" and executable is None:
        raise HTTPException(409, FFMPEG_MISSING_MESSAGE)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if fmt == "wav":
            shutil.copyfile(source, target)
        else:
            assert executable is not None
            run_ffmpeg(executable, source, target, fmt)
    except HTTPException:
        shutil.rmtree(target.parent, ignore_errors=True)
        raise


def export_sfx_asset(session: Session, asset: Asset, body: ExportCreate) -> dict:
    project = get_or_404(session, Project, asset.project_id)
    source = safe_path(asset.path)
    if not source.is_file():
        raise HTTPException(404, "File not found")
    try:
        asset_metadata = json.loads(asset.metadata_json)
    except ValueError:
        asset_metadata = {}
    model_id = asset_metadata.get("model")
    model = next(
        (
            entry
            for entry in registry()
            if entry.get("task") == "sfx" and entry.get("id") == model_id
        ),
        None,
    )
    if model is None:
        raise HTTPException(
            422, "SFX asset does not reference a registry SFX model"
        )
    export_id = uid()
    target = (
        data_dir()
        / "projects"
        / project.id
        / "sfx"
        / "exports"
        / export_id
        / f"{export_id}.{body.format}"
    )
    write_export_audio(source, target, body.format)
    mime = {"wav": "audio/wav", "mp3": "audio/mpeg", "flac": "audio/flac"}[body.format]
    backend = asset_metadata.get("backend", "mock")
    is_mock = bool(asset_metadata.get("mock", backend == "mock"))
    provenance = {
        "app": "OpenMusic Studio",
        "model": model_id,
        "license": model.get("weights_license"),
        "prompt": asset_metadata.get("prompt"),
        "seed": asset_metadata.get("seed"),
        "created_at": now().isoformat(),
        "ai_generated": True,
        "backend": backend,
        "mock": is_mock,
        "mock_sfx": is_mock,
        "sfx": {
            "model": model_id,
            "prompt": asset_metadata.get("prompt"),
            "duration": asset.duration_s,
            "backend": backend,
            "mock": is_mock,
        },
        "metadata": asset_metadata,
    }
    target.with_suffix(".json").write_text(
        json.dumps(provenance, indent=2), encoding="utf-8"
    )
    attributed = [model] if model.get("attribution_required") else []
    notice = notice_text(attributed)
    if is_mock:
        notice += (
            "\nNote: this SFX export is a deterministic mock preview (mock_sfx), "
            "not output from the listed model.\n"
        )
    (target.parent / "NOTICE.txt").write_text(notice, encoding="utf-8")
    exported = Asset(
        id=export_id,
        project_id=project.id,
        song_id=None,
        generation_id=None,
        kind="export",
        path=str(target),
        mime=mime,
        duration_s=asset.duration_s,
    )
    session.add(exported)
    session.commit()
    return {"export_id": export_id, "status": "succeeded"}


def export_speech_asset(session: Session, asset: Asset, body: ExportCreate) -> dict:
    project = get_or_404(session, Project, asset.project_id)
    source = safe_path(asset.path)
    if not source.is_file():
        raise HTTPException(404, "File not found")
    try:
        asset_metadata = json.loads(asset.metadata_json)
    except ValueError:
        asset_metadata = {}
    model_id = asset_metadata.get("model")
    model = next(
        (
            entry
            for entry in registry()
            if entry.get("task") == "tts" and entry.get("id") == model_id
        ),
        None,
    )
    if model is None:
        raise HTTPException(
            422, "Speech asset does not reference a registry TTS model"
        )
    export_id = uid()
    target = (
        data_dir()
        / "projects"
        / project.id
        / "tts"
        / "exports"
        / export_id
        / f"{export_id}.{body.format}"
    )
    write_export_audio(source, target, body.format)
    mime = {"wav": "audio/wav", "mp3": "audio/mpeg", "flac": "audio/flac"}[body.format]
    backend = asset_metadata.get("backend", "mock")
    is_mock = bool(asset_metadata.get("mock", backend == "mock"))
    mock_clone_preview = bool(asset_metadata.get("mock_clone_preview", False))
    provenance = {
        "app": "OpenMusic Studio",
        "model": model_id,
        "license": model.get("weights_license"),
        "voice": asset_metadata.get("voice"),
        "text": asset_metadata.get("text"),
        "speed": asset_metadata.get("speed"),
        "created_at": now().isoformat(),
        "ai_generated": True,
        "backend": backend,
        "mock": is_mock,
        "mock_speech": is_mock,
        "mock_clone_preview": mock_clone_preview,
        "speech": {
            "model": model_id,
            "voice": asset_metadata.get("voice"),
            "text": asset_metadata.get("text"),
            "backend": backend,
            "mock": is_mock,
        },
        "metadata": asset_metadata,
    }
    target.with_suffix(".json").write_text(
        json.dumps(provenance, indent=2), encoding="utf-8"
    )
    attributed = [model] if model.get("attribution_required") else []
    notice = notice_text(attributed)
    notice += (
        "\nEU AI Act Article 50 disclosure:\n"
        f"{SPEECH_ARTICLE_50_DISCLOSURE}\n"
    )
    if is_mock:
        notice += (
            "\nNote: this speech export is a deterministic mock preview (mock_speech), "
            "not output from the listed model.\n"
        )
    if mock_clone_preview:
        notice += (
            "The experimental voice-clone preview is reference-seeded mock audio, "
            "not a real voice clone.\n"
        )
    (target.parent / "NOTICE.txt").write_text(notice, encoding="utf-8")
    exported = Asset(
        id=export_id,
        project_id=project.id,
        song_id=None,
        generation_id=None,
        kind="export",
        path=str(target),
        mime=mime,
        duration_s=asset.duration_s,
    )
    session.add(exported)
    session.commit()
    return {"export_id": export_id, "status": "succeeded"}


def export_video_asset(session: Session, asset: Asset, body: ExportCreate) -> dict:
    """Passthrough MP4 export that keeps the render provenance and NOTICE."""
    project = get_or_404(session, Project, asset.project_id)
    source = safe_path(asset.path)
    if not source.is_file():
        raise HTTPException(404, "File not found")
    export_id = uid()
    target = (
        data_dir()
        / "projects"
        / project.id
        / "video"
        / "exports"
        / export_id
        / f"{export_id}.mp4"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    sidecar_source = source.with_suffix(".json")
    try:
        provenance = json.loads(sidecar_source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        provenance = {}
    if not isinstance(provenance, dict):
        provenance = {}
    provenance["export"] = {
        "exported_at": now().isoformat(),
        "source_asset_id": asset.id,
        "format": "mp4",
        "passthrough": True,
    }
    target.with_suffix(".json").write_text(
        json.dumps(provenance, indent=2), encoding="utf-8"
    )
    notice_source = source.parent / "NOTICE.txt"
    if notice_source.is_file():
        shutil.copyfile(notice_source, target.parent / "NOTICE.txt")
    else:
        (target.parent / "NOTICE.txt").write_text(
            notice_text(
                [
                    model
                    for model in provenance.get("models", [])
                    if isinstance(model, dict) and model.get("attribution_required")
                ]
            ),
            encoding="utf-8",
        )
    exported = Asset(
        id=export_id,
        project_id=project.id,
        song_id=None,
        generation_id=None,
        kind="export",
        path=str(target),
        mime="video/mp4",
        duration_s=asset.duration_s,
    )
    session.add(exported)
    session.commit()
    return {"export_id": export_id, "status": "succeeded"}


@app.post("/api/exports")
def export_create(body: ExportCreate, request: Request) -> dict:
    assert_same_origin(request)
    with Session(app.state.engine) as s:
        asset = get_or_404(s, Asset, body.asset_id)
        if body.format == "mp4":
            if asset.kind != "video":
                raise HTTPException(
                    422, "MP4 export is only available for video assets"
                )
            return export_video_asset(s, asset, body)
        if asset.kind == "video":
            raise HTTPException(422, "Video assets can only be exported as MP4")
        if asset.kind == "sfx":
            return export_sfx_asset(s, asset, body)
        if asset.kind == "speech":
            return export_speech_asset(s, asset, body)
        if asset.kind not in {"audio", "stem", "vocal"} or not asset.song_id:
            raise HTTPException(422, "Only generated audio can be exported")
        if asset.kind != "vocal" and not asset.generation_id:
            raise HTTPException(422, "Only generated audio can be exported")
        song = get_or_404(s, Song, asset.song_id)
        job = s.get(Generation, asset.generation_id) if asset.generation_id else None
        source = safe_path(asset.path)
        if not source.is_file():
            raise HTTPException(404, "File not found")
        export_id = uid()
        target = (
            data_dir()
            / "projects"
            / song.project_id
            / "songs"
            / song.id
            / "exports"
            / export_id
            / f"{export_id}.{body.format}"
        )
        write_export_audio(source, target, body.format)
        mime = {"wav": "audio/wav", "mp3": "audio/mpeg", "flac": "audio/flac"}[body.format]
        model = find_model(song.model_id)
        request_data = None
        if job is not None:
            try:
                request_data = MusicRequest.model_validate_json(job.input_json)
            except ValueError:
                request_data = None
        asset_metadata = json.loads(asset.metadata_json)
        used_backend = asset_metadata.get("backend", "mock")
        asset_seed = asset_metadata.get("seed")
        provenance = {
            "app": "OpenMusic Studio",
            "model": song.model_id,
            "license": model.get("weights_license"),
            "prompt": request_data.prompt if request_data is not None else song.prompt,
            "lyrics": request_data.lyrics if request_data is not None else song.lyrics,
            "seed": (
                (job.seed if job is not None else None)
                if asset_seed is None
                else asset_seed
            ),
            "created_at": now().isoformat(),
            "ai_generated": True,
            "backend": used_backend,
            "mock": (
                bool(asset_metadata.get("mock_vocal", True))
                if asset.kind == "vocal"
                else used_backend == "mock"
            ),
            "metadata": asset_metadata,
        }
        if asset.kind == "vocal" or isinstance(asset_metadata.get("mock_vocal"), bool):
            mock_vocal = asset_metadata.get("mock_vocal", True)
            provenance["experimental"] = True
            provenance["mock"] = bool(mock_vocal)
            vocal_prov: dict[str, Any] = {
                "voice": asset_metadata.get("voice"),
                "reference_asset_id": asset_metadata.get("reference_asset_id"),
                "experimental": True,
                "mock_vocal": bool(mock_vocal),
                "mock_clone_preview": bool(asset_metadata.get("mock_clone_preview")),
            }
            if asset_metadata.get("reference_transcript"):
                vocal_prov["reference_transcript"] = asset_metadata.get(
                    "reference_transcript"
                )
            article_50 = asset_metadata.get("article_50_disclosure")
            if article_50:
                vocal_prov["article_50_disclosure"] = article_50
            provenance["vocal"] = vocal_prov
        target.with_suffix(".json").write_text(json.dumps(provenance, indent=2), encoding="utf-8")
        (target.parent / "NOTICE.txt").write_text(
            notice_text(export_attributions(s, song, job, asset_metadata)),
            encoding="utf-8",
        )
        exported = Asset(
            id=export_id,
            project_id=song.project_id,
            song_id=song.id,
            generation_id=job.id if job is not None else None,
            kind="export",
            path=str(target),
            mime=mime,
            duration_s=asset.duration_s,
        )
        s.add(exported)
        s.commit()
        return {"export_id": export_id, "status": "succeeded"}


@app.get("/api/exports/{export_id}/file")
def export_file(export_id: str) -> FileResponse:
    with Session(app.state.engine) as s:
        asset = get_or_404(s, Asset, export_id)
        if asset.kind != "export":
            raise HTTPException(404, "Export not found")
        path = safe_path(asset.path)
        if not path.is_file():
            raise HTTPException(404, "File not found")
        return FileResponse(
            path, media_type=asset.mime, filename=f"openmusic-export{path.suffix}"
        )


@app.get("/", response_model=None)
def spa_index() -> Response:
    dist = web_dist_dir()
    index = dist / "index.html"
    if not index.is_file():
        return web_build_missing()
    return FileResponse(index)


@app.get("/assets/{asset_path:path}", response_model=None)
def spa_assets(asset_path: str) -> Response:
    dist = web_dist_dir()
    if not (dist / "index.html").is_file():
        return web_build_missing()
    path = safe_web_path(dist / "assets", asset_path)
    if path is None or not path.is_file():
        raise HTTPException(404, "Not found")
    return FileResponse(path)


@app.get("/{full_path:path}", response_model=None)
def spa_fallback(full_path: str) -> Response:
    if not is_spa_deep_link(full_path):
        raise HTTPException(404, "Not found")
    dist = web_dist_dir()
    index = dist / "index.html"
    if not index.is_file():
        return web_build_missing()
    return FileResponse(index)


def _parse_port(value: str) -> int:
    if not value.isdigit() and not (value.startswith("-") and value[1:].isdigit()):
        raise argparse.ArgumentTypeError(f"invalid port: {value!r}")
    port = int(value)
    if port < 0 or port > 65535:
        raise argparse.ArgumentTypeError(f"invalid port: {value!r}")
    return port


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="openmusic", description="OpenMusic Studio local API")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (IPv4 loopback only)")
    parser.add_argument("--port", type=_parse_port, default=0, help="Bind port (0 = OS chooses)")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Override OPENMUSIC_DATA_DIR / platform data directory",
    )
    return parser


def api_log_path(base: Path | None = None) -> Path:
    root = (base or data_dir()).resolve()
    return root / "logs" / "api.log"


def configure_file_logging(log_path: Path) -> dict[str, Any]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
        },
        "handlers": {
            "file": {
                "class": "logging.FileHandler",
                "filename": str(log_path),
                "formatter": "default",
                "encoding": "utf-8",
            },
        },
        "root": {"level": "INFO", "handlers": ["file"]},
        "loggers": {
            "uvicorn": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.access": {"handlers": ["file"], "level": "INFO", "propagate": False},
        },
    }


def main(argv: list[str] | None = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.host != "127.0.0.1":
        parser.error("host must be 127.0.0.1 (IPv4 loopback only)")
    if args.data_dir is not None:
        os.environ["OPENMUSIC_DATA_DIR"] = str(args.data_dir.expanduser().resolve())
    log_path = api_log_path()
    log_config = configure_file_logging(log_path)
    dictConfig(log_config)
    logging.getLogger("openmusic").info("Starting OpenMusic API; logs at %s", log_path)
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_config=log_config,
        access_log=True,
    )
