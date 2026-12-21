"""Shared offline seeding helpers for the Phase 3 acceptance tests."""

import asyncio
import json
import sys
import wave
from io import BytesIO
from pathlib import Path
from typing import Any

from openmusic import main


def wav_bytes(seconds: float = 0.5) -> bytes:
    stream = BytesIO()
    with wave.open(stream, "wb") as output:
        output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        output.writeframes(b"\x00\x00" * int(8000 * seconds))
    return stream.getvalue()


def seed_song(
    project_id: str,
    *,
    title: str = "Seed song",
    prompt: str = "seed prompt",
    lyrics: str | None = None,
    model_id: str = "ace-step-1.5",
    instrumental: bool = False,
    favorite: bool = False,
    created_at: Any = None,
) -> dict[str, str]:
    """Insert a succeeded generation with one audio asset; return the ids."""
    engine = main.app.state.engine
    with main.Session(engine) as session:
        song = main.Song(
            project_id=project_id,
            title=title,
            prompt=prompt,
            lyrics=lyrics,
            model_id=model_id,
            instrumental=instrumental,
        )
        if created_at is not None:
            song.created_at = created_at
            song.updated_at = created_at
        session.add(song)
        session.commit()
        session.refresh(song)
        audio_path = main.data_dir() / "seed" / f"{song.id}.wav"
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        audio_path.write_bytes(wav_bytes())
        generation = main.Generation(
            song_id=song.id,
            version=1,
            status="succeeded",
            progress=100,
            stage="done",
            input_json=main.MusicRequest(prompt=prompt).model_dump_json(),
            favorite=favorite,
        )
        session.add(generation)
        session.commit()
        session.refresh(generation)
        asset = main.Asset(
            project_id=project_id,
            song_id=song.id,
            generation_id=generation.id,
            kind="audio",
            path=str(audio_path),
            mime="audio/wav",
            duration_s=0.5,
            metadata_json=json.dumps(
                {"seed": 7, "model": model_id, "backend": "mock", "variant": 0}
            ),
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        generation.output_json = json.dumps(
            {"asset_id": asset.id, "asset_ids": [asset.id]}
        )
        session.add(generation)
        session.commit()
        return {
            "song_id": song.id,
            "generation_id": generation.id,
            "asset_id": asset.id,
            "path": str(audio_path),
        }


class FakeStemBackend:
    """Offline stems backend; optionally slow or failing."""

    name = "fake"

    def __init__(self, *, delay: float = 0.0, fail: bool = False) -> None:
        self.delay = delay
        self.fail = fail
        self.calls: list[tuple[str, str]] = []

    async def is_available(self) -> bool:
        return True

    async def separate(self, audio_path, out_dir, on_progress):
        self.calls.append((str(audio_path), str(out_dir)))
        await on_progress(42, "separating")
        out_dir.mkdir(parents=True, exist_ok=True)
        stems = []
        for name in ("vocals", "drums", "bass", "other"):
            path = out_dir / f"{name}.wav"
            path.write_bytes(audio_path.read_bytes())
            stems.append((name, path))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("demucs exploded")
        return stems


FFMPEG_SHIM = """import os
import pathlib
import sys

args = sys.argv[1:]
log = os.environ["OPENMUSIC_FFMPEG_SHIM_LOG"]
with open(log, "a", encoding="utf-8") as handle:
    handle.write(" ".join(args) + "\\n")
source = pathlib.Path(args[args.index("-i") + 1])
target = pathlib.Path(args[-1])
target.write_bytes(b"SHIM:" + source.read_bytes())
"""


def install_ffmpeg_shim(root: Path, monkeypatch) -> Path:
    """Put a Python-backed ffmpeg.bat on the configured executable path."""
    shim_dir = root / "ffmpeg-shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    log = shim_dir / "args.log"
    script = shim_dir / "shim.py"
    script.write_text(FFMPEG_SHIM, encoding="utf-8")
    batch = shim_dir / "ffmpeg.bat"
    batch.write_text(
        f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="ascii"
    )
    monkeypatch.setenv("OPENMUSIC_FFMPEG_SHIM_LOG", str(log))
    monkeypatch.setenv("OPENMUSIC_FFMPEG_PATH", str(batch))
    return log
