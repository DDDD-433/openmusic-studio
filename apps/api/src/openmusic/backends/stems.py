"""Stem-separation backend protocol and the external Demucs adapter.

Demucs is an optional external process, detected like FFmpeg: OpenMusic Studio
never bundles it or its weights. The pretrained weights are research-only, so
the API gates every request through the registry's restricted-model rules.
"""

import asyncio
import os
import re
import shutil
from pathlib import Path
from typing import Protocol

from openmusic.backends.base import ProgressFn

STEM_NAMES = ("vocals", "drums", "bass", "other")

DEMUCS_INSTALL_HINT = (
    "Demucs is not installed. Install it with 'pip install demucs' and put 'demucs' on "
    "PATH (or set OPENMUSIC_DEMUCS_PATH). OpenMusic Studio never bundles Demucs or its "
    "weights; external Demucs downloads checkpoints on first run unless cached offline "
    "with HF_HOME and HF_HUB_OFFLINE=1. The pretrained weights are research-only."
)

_PERCENT = re.compile(r"(\d{1,3})%")
_ERROR_TAIL_CHARS = 500


class StemBackend(Protocol):
    """A stem separator; ``separate`` returns (stem name, output path) pairs."""

    name: str

    async def is_available(self) -> bool: ...

    async def separate(
        self, audio_path: Path, out_dir: Path, on_progress: ProgressFn
    ) -> list[tuple[str, Path]]: ...


def demucs_path() -> str | None:
    """Resolve the Demucs executable from the env override or PATH."""
    override = os.environ.get("OPENMUSIC_DEMUCS_PATH")
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return None
    return shutil.which("demucs")


class DemucsStemBackend:
    """Run the Demucs CLI as a subprocess and return its four htdemucs stems."""

    name = "demucs"

    def __init__(self, executable: str | None = None, model: str = "htdemucs") -> None:
        self.executable = executable if executable is not None else demucs_path()
        self.model = model

    async def is_available(self) -> bool:
        if not self.executable:
            return False
        return Path(self.executable).is_file() or shutil.which(self.executable) is not None

    async def separate(
        self, audio_path: Path, out_dir: Path, on_progress: ProgressFn
    ) -> list[tuple[str, Path]]:
        if not self.executable:
            raise RuntimeError(DEMUCS_INSTALL_HINT)
        out_dir.mkdir(parents=True, exist_ok=True)
        await on_progress(1, "separating")
        env = os.environ.copy()
        for key in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HF_HUB_ENABLE_HF_TRANSFER"):
            env.pop(key, None)
        process = await asyncio.create_subprocess_exec(
            self.executable,
            "-n",
            self.model,
            "-o",
            str(out_dir),
            str(audio_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        output: list[str] = []
        last = 1
        try:
            assert process.stdout is not None
            while chunk := await process.stdout.read(4096):
                text = chunk.decode("utf-8", errors="replace")
                output.append(text)
                matches = _PERCENT.findall(text)
                if matches:
                    value = max(1, min(95, int(matches[-1])))
                    if value > last:
                        last = value
                        await on_progress(value, "separating")
            code = await process.wait()
        except asyncio.CancelledError:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        if code != 0:
            tail = "".join(output).strip()[-_ERROR_TAIL_CHARS:]
            raise RuntimeError(f"Demucs failed (exit {code}): {tail or 'no error output'}")
        stems: list[tuple[str, Path]] = []
        for name in STEM_NAMES:
            candidates = sorted(out_dir.rglob(f"{name}.wav"))
            if not candidates:
                raise RuntimeError(f"Demucs did not produce the '{name}' stem")
            stems.append((name, candidates[0]))
        await on_progress(95, "finalizing")
        return stems
