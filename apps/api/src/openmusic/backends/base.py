from collections.abc import Awaitable, Callable
from typing import Literal, Protocol

from pydantic import BaseModel, Field


class MusicRequest(BaseModel):
    prompt: str
    lyrics: str | None = None
    duration_s: int = 30
    task: Literal["text2music", "instrumental", "cover", "repaint", "extend"] = "text2music"
    bpm: int | None = None
    key: str | None = None
    seed: int | None = None
    variants: int = 1
    reference_audio_path: str | None = None
    reference_asset_id: str | None = None
    audio_cover_strength: float = Field(default=1.0, ge=0.0, le=1.0)
    thinking: bool = False
    repaint_start_s: float | None = None
    repaint_end_s: float | None = None
    extend_by_s: int | None = None
    model: str | None = None


class MusicResultVariant(BaseModel):
    """One output of a batch run. Index 0 mirrors the primary MusicResult fields."""

    output_path: str
    duration_s: float
    seed: int | None = None
    metadata: dict = Field(default_factory=dict)


class MusicResult(BaseModel):
    output_path: str
    duration_s: float
    sample_rate: int
    channels: int
    seed: int | None = None
    metadata: dict = Field(default_factory=dict)
    # All outputs of a batch run (variants > 1), primary first. Empty for
    # single-output runs; consumers fall back to the primary fields.
    variants: list[MusicResultVariant] = Field(default_factory=list)


ProgressFn = Callable[[int, str], Awaitable[None]]


class MusicBackend(Protocol):
    name: str

    async def is_available(self) -> bool: ...
    async def generate(self, req: MusicRequest, on_progress: ProgressFn) -> MusicResult: ...
    async def cancel(self) -> None: ...
