# OpenMusic Studio — Build Specification

**Version:** 0.1 (music-first)
**Target:** local-first desktop-capable web app, Windows primary
**Working name:** OpenMusic Studio (`openmusic-studio`)

---

## 1. Mission

Build a free, local, open-weights music workstation that feels like a credible alternative to Suno/Udio for the core loop:

> describe a song → generate it → audition versions → edit a section → export.

The first release is **music only**. SFX, TTS, and video are later phases. The architecture must leave room for them, but the product must not pretend to have them yet.

---

## 2. Release scope

### In scope (Phases 0–4)
- Projects, songs, versions, assets.
- Text-to-music with optional lyrics.
- Instrumental mode.
- Cover from a reference track.
- Repaint a selected region.
- Extend a track (backend-dependent).
- Batch generation (2–8 variants).
- Presets, personas, LoRA training UI.
- Stem separation (Demucs) and export.
- License-aware model manager.
- Provenance sidecar on export.

### Out of scope (until later phases)
- TTS narration.
- SFX generation.
- Video assembly.
- Accounts, cloud sync, payments.
- Mobile app.
- Full DAW, full MIDI editor, mixing console.
- Multi-user collaboration.

---

## 3. Product principles

1. **Music first.** Do not scaffold TTS/SFX/video screens in Phase 0.
2. **Mock first.** The app must run with zero models and zero GPU.
3. **Local-first, offline by default.** No cloud calls after setup.
4. **License-aware.** Every model has a machine-readable license record; restrictions are visible.
5. **Swappable backends.** ACE-Step is an adapter, not the architecture.
6. **Provenance on export.** Every exported file gets a sidecar JSON.
7. **No lock-in.** The model registry is data, not code.
8. **One screen, one job.** Studio creates; Song workspace edits; Library organizes; Models manages.

---

## 4. Hard constraints

### Licensing
Default build may only use models that are safe for commercial use.

**Tier A (approved default):**
- ACE-Step 1.5 — MIT
- HeartMuLa 3B — Apache-2.0
- DiffRhythm 2 — Apache-2.0

**Tier B (opt-in, gated):**
- Stable Audio 3.0 Small/Medium — Stability Community License, free under $1M annual revenue
- YuE2 3B — CC BY-NC 4.0 for companies; individual creators may monetize outputs
- LeVo 2 / SongGeneration 2 — academic/research only; block in commercial mode

**Never in the default build:**
- MusicGen weights (CC BY-NC 4.0)
- AudioGen (CC BY-NC 4.0)
- Any model whose card says "research only" without a commercial carve-out.

### Technical
- Windows primary; macOS/Linux must not be broken.
- Python 3.11–3.12, Node 20+, pnpm, `uv`.
- API binds to `127.0.0.1` only.
- No global Python installs; use `uv`.
- Use `pathlib` + `platformdirs`; no hard-coded `C:\`.
- No bundled GPL binaries in the default installer.
- FFmpeg detected from `PATH`; if missing, disable the features that need it with a clear message.
- Tests must not download models, call the network, or require a GPU.

### Code quality
- Type hints on public Python functions.
- Pydantic models at API boundaries.
- No secrets in the repo.
- No dead code or speculative abstractions.
- Conventional commits.
- Ask before adding a dependency >5 MB.

---

## 5. Recommended stack

### Frontend
- React 18 + TypeScript + Vite
- Tailwind CSS + shadcn/ui-style primitives (copy in, don't add a heavy kit)
- TanStack Query for server state
- Zustand for ephemeral UI state
- React Router
- wavesurfer.js for waveforms
- react-hook-form + zod
- EventSource for SSE; polling fallback

### Backend
- Python 3.11 + FastAPI + Uvicorn
- SQLModel + SQLite (MVP); migration path to Alembic later
- Pydantic v2
- `httpx` for ACE-Step
- `soundfile`, `numpy`, `librosa` for audio inspection
- `platformdirs` for storage paths
- In-process async job queue (no Redis/Celery)
- `ffmpeg` subprocess wrapper for transcoding and stems

### Packaging (Phase 8)
- Start as a local web app.
- Add Tauri v2 in Phase 8 only.
- Electron is an acceptable fallback if Tauri blocks progress; document the trade-off.

---

## 6. Repo layout

```
openmusic-studio/
  apps/
    api/
      src/openmusic/
        main.py
        config.py
        db.py
        models.py
        schemas.py
        routers/
          health.py
          projects.py
          songs.py
          generations.py
          models.py
          system.py
        backends/
          base.py
          mock.py
          acestep.py
        services/
          jobs.py
          storage.py
          registry.py
          licensing.py
          provenance.py
          audio.py
        vocal/               # phase 4 only
      tests/
    web/
      src/
        app/
        components/
        features/
          studio/
          song/
          library/
          models/
          settings/
          vocal/             # phase 4 only
        lib/
          api.ts
          sse.ts
          types.ts
      tests/
  models/
    registry.json
    licenses/
  scripts/
    dev.ps1
    dev.sh
    check.ps1
    check-backends.py
  storage/                  # gitignored runtime data
  docs/
    LICENSE-RESEARCH.md
    ARCHITECTURE.md
    API.md
    DECISIONS.md
  pyproject.toml
  package.json
  pnpm-workspace.yaml
  README.md
```

---

## 7. Domain model

Use SQLModel. Keep the MVP small.

```python
class Project(SQLModel, table=True):
    id: str
    name: str
    created_at: datetime
    updated_at: datetime
    settings_json: str = "{}"

class Song(SQLModel, table=True):
    id: str
    project_id: str
    title: str
    prompt: str
    lyrics: str | None = None
    instrumental: bool = False
    model_id: str
    created_at: datetime
    updated_at: datetime
    cover_asset_id: str | None = None

class Generation(SQLModel, table=True):
    id: str
    song_id: str
    version: int
    status: str                # queued | running | succeeded | failed | cancelled
    progress: int = 0
    stage: str = ""
    input_json: str
    output_json: str | None = None
    error: str | None = None
    seed: int | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    cancel_requested: bool = False

class Asset(SQLModel, table=True):
    id: str
    project_id: str
    song_id: str | None = None
    generation_id: str | None = None
    kind: str                  # audio | stem | image | sidecar
    path: str
    mime: str
    duration_s: float | None = None
    metadata_json: str = "{}"
    created_at: datetime

class Preset(SQLModel, table=True):
    id: str
    name: str
    kind: str                  # style | persona | lyrics
    data_json: str
    created_at: datetime

class LicenseAcceptance(SQLModel, table=True):
    id: str
    model_id: str
    license_hash: str
    accepted_at: datetime
```

### Storage layout

```
<app_data_dir>/openmusic-studio/
  db.sqlite
  projects/<project_id>/
    project.json
    songs/<song_id>/
      song.json
      generations/<generation_id>/output.wav
      stems/
      exports/
  models/
  logs/
  licenses/
```

Use `platformdirs.user_data_dir("OpenMusicStudio")`. Override with `OPENMUSIC_DATA_DIR` for tests.

---

## 8. Backend contract

Define the protocol in `apps/api/src/openmusic/backends/base.py`. Routers must not depend on a concrete model.

```python
from typing import Protocol, Literal, Callable, Awaitable
from pydantic import BaseModel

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
    repaint_start_s: float | None = None
    repaint_end_s: float | None = None
    extend_by_s: int | None = None
    model: str | None = None          # backend-specific checkpoint name

class MusicResult(BaseModel):
    output_path: str
    duration_s: float
    sample_rate: int
    channels: int
    seed: int | None = None
    metadata: dict = {}

ProgressFn = Callable[[int, str], Awaitable[None]]

class MusicBackend(Protocol):
    name: str
    async def is_available(self) -> bool: ...
    async def generate(self, req: MusicRequest, on_progress: ProgressFn) -> MusicResult: ...
    async def cancel(self) -> None: ...
```

### Mock backend requirements
- Write a real WAV file (simple synthesized chord/melody) so waveforms and exports work.
- Emit progress every ~250 ms: 0 → 100, with stages `queued`, `planning`, `diffusion`, `decoding`, `done`.
- Total ~2–4 seconds.
- No network.
- Support cancellation.
- Deterministic seed derived from the prompt.

### ACE-Step backend requirements
- Talk to `acestep-api` at `ACESTEP_API_URL` (default `http://127.0.0.1:8001`).
- Use `POST /release_task`, then poll `POST /query_result`.
- Download audio from `GET /v1/audio?path=...`.
- Parse the `result` field (a JSON string) and copy seed/metadata.
- `is_available()` calls `GET /health`.
- If the server is unavailable, return a clear error; do not silently switch to mock in production mode.
- No fake progress: ACE-Step exposes task status, not diffusion step. Estimate progress from elapsed time and `/v1/stats` average job time, and label the stage honestly (`queued`, `running`, `downloading`).

---

## 9. ACE-Step adapter mapping

This is the real API. Do not invent endpoints.

### Endpoints
| Purpose | Method | Path |
|---|---|---|
| Health | GET | `/health` |
| Create task | POST | `/release_task` |
| Query tasks | POST | `/query_result` |
| Download audio | GET | `/v1/audio?path=...` |
| List models | GET | `/v1/models` |
| Stats | GET | `/v1/stats` |
| Format/enhance input | POST | `/format_input` |
| Random sample | POST | `/create_random_sample` |

### Response wrapper
```json
{ "data": { ... }, "code": 200, "error": null, "timestamp": 1700000000000, "extra": null }
```

### Task status
- `0` = queued/running
- `1` = succeeded
- `2` = failed

### Internal → ACE-Step mapping
| Internal | ACE-Step field | Notes |
|---|---|---|
| `prompt` | `prompt` | Also aliased as `caption`. |
| `lyrics` | `lyrics` | Use `[Instrumental]` for instrumental tracks. |
| `duration_s` | `audio_duration` | 10–600 seconds. |
| `task=text2music` | `task_type=text2music` | |
| `task=instrumental` | `task_type=text2music` + `lyrics="[Instrumental]"` | |
| `bpm` | `bpm` | 30–300. |
| `key` | `key_scale` | e.g. `C Major`, `Am`. |
| `seed` | `seed` + `use_random_seed=false` | |
| `variants` | `batch_size` | Max 8. |
| `task=cover` | `task_type=cover` + `src_audio_path` + `audio_cover_strength` | |
| `task=repaint` | `task_type=repaint` + `src_audio_path` + `repainting_start` + `repainting_end` + `chunk_mask_mode="explicit"` | |
| `task=extend` | `task_type=complete` + `src_audio_path` + `instruction` | Base model only; disable if unsupported. |
| `model` | `model` | e.g. `acestep-v15-turbo`, `acestep-v15-xl-turbo`. |
| output format | `audio_format` | `flac`, `mp3`, `wav`, `wav32`. |

### Important behaviors
- `thinking` enables the 5Hz LM for `text2music`, `lego`, `complete`. It is **ignored** for `cover`, `repaint`, `extract`.
- `sample_query` / `description` is the "idea mode" input for `create_sample`.
- `use_format=true` runs LM enhancement on caption/lyrics.
- `audio_cover_strength` 0.0–1.0; lower = looser interpretation.
- `repainting_end=-1` means end of audio.
- The `result` field is a JSON **string**; parse it into a list.
- Cancellation: the public API has no documented cancel endpoint. Mark the job cancelled locally and stop polling; state clearly that the upstream task may continue.

---

## 10. Internal API summary

Full request/response examples are in `API_CONTRACT.md`.

### System
- `GET /api/health`
- `GET /api/system`

### Projects
- `POST /api/projects`
- `GET /api/projects`
- `GET /api/projects/{id}`
- `PATCH /api/projects/{id}`
- `DELETE /api/projects/{id}`

### Songs
- `POST /api/songs` → song + first generation
- `GET /api/songs?project_id=`
- `GET /api/songs/{id}`
- `PATCH /api/songs/{id}`
- `DELETE /api/songs/{id}`
- `POST /api/songs/{id}/versions`
- `POST /api/songs/{id}/repaint`
- `POST /api/songs/{id}/extend`
- `POST /api/songs/{id}/cover`

### Generations
- `GET /api/generations/{id}`
- `GET /api/generations/{id}/events` (SSE)
- `POST /api/generations/{id}/cancel`

### Assets / exports
- `GET /api/assets/{id}`
- `GET /api/assets/{id}/file`
- `POST /api/exports`
- `GET /api/exports/{id}/file`

### Models / licenses
- `GET /api/models`
- `POST /api/models/{id}/accept-license`
- `GET /api/licenses/{id}`

---

## 11. License registry and gating

`models/registry.json` is the single source of truth. Each entry:

```json
{
  "id": "ace-step-1.5",
  "name": "ACE-Step 1.5",
  "task": "music",
  "tier": "A",
  "backend": "acestep",
  "version": "1.5",
  "weights_license": "MIT",
  "commercial_ok": true,
  "revenue_cap_usd": null,
  "mau_cap": null,
  "territory_exclusions": [],
  "attribution_required": true,
  "watermark_required": false,
  "source_url": "https://github.com/ace-step/ACE-Step-1.5",
  "license_url": "https://github.com/ace-step/ACE-Step-1.5/blob/main/LICENSE",
  "license_snapshot": "licenses/ace-step-1.5-MIT.txt",
  "notes": "Full songs with vocals, 10 min, 50+ languages."
}
```

### Gating rules
- `commercial_ok=false` → red badge; blocked unless `settings.allow_noncommercial=true`.
- `revenue_cap_usd` exceeded → red badge; blocked in commercial mode.
- `mau_cap` exceeded → red badge; blocked in commercial mode.
- Country in `territory_exclusions` → blocked.
- `attribution_required` → include in `NOTICE` and About.
- `watermark_required` → show a "watermarked" badge; never strip it.
- Commercial mode defaults to `true`; Tier B models sit behind an explicit "Enable restricted models" toggle with a plain-English warning.

---

## 12. UI specification

Dark studio aesthetic. Functional first; no marketing landing page.

### Shell
- Left sidebar: Studio, Library, Models, Settings.
- Top bar: project selector, backend status dot, GPU/CPU indicator, export button.
- Bottom: persistent mini-player when audio is playing.
- Later phases add Narrate and Video.

### Studio
Modes: **Idea** and **Custom**.
- Idea: one prompt box — "Describe your song — style, mood, subject, instruments."
- Custom: separate **Style** and **Lyrics** fields, plus reference audio.
- Instrumental toggle.
- Advanced drawer: model (license badge), duration (10 s–10 min), BPM, key, seed, variants.
- Generate button; disabled if no model or license blocked.
- Progress: stage, percentage, elapsed, cancel.
- Result: go to Song workspace with the new version playing.

### Song workspace
- Header: title, model badge, seed, duration, export.
- Version tabs: V1, V2, V3 with seed/model metadata.
- Waveform player with region selection.
- Actions: Regenerate, Repaint selection, Extend, Cover, Create variation, Export.
- Lyrics panel with section tags highlighted.
- Generation history with status/error details.

### Library
- Grid/list of songs with generated color cover, title, duration, model badge, date.
- Filters: project, model, instrumental/vocal, date, favorite.
- Preview, reveal in folder, delete with confirmation.

### Models
- Cards: name, task, size, installed status, license badge, commercial status, restriction summary, source.
- View license opens the archived text.
- Tier B collapsed by default with a warning.

### Settings
- Data directory + open folder.
- ACE-Step API URL.
- FFmpeg path.
- Commercial mode, annual revenue, MAU, country.
- Clear cache / delete all data.

### UX rules
- Space play/pause, Ctrl+Enter generate, Esc cancel.
- Destructive actions require confirmation.
- Every error has a human-readable message and "copy details".
- No spinner without text; no silent failures.

---

## 13. Testing and quality gates

### Backend
- `pytest` + `httpx.AsyncClient` + `tmp_path`.
- Mock backend writes valid WAVs.
- ACE-Step adapter tested with `httpx.MockTransport` against fake `/release_task`, `/query_result`, `/v1/audio`.
- License gating tests: commercial mode, revenue cap, MAU cap, territory, restricted toggle.
- Cancellation and failure-path tests.
- Path-safety tests (no writes outside data dir).
- Ruff required; mypy best-effort on new code.

### Frontend
- Vitest + React Testing Library.
- Playwright smoke: create project → create song → generate mock → play → switch version → export.
- ESLint + Prettier.
- No `any` in new public types unless justified.

### Commands
```bash
uv sync
uv run pytest -q
uv run ruff check .
uv run mypy apps/api/src/openmusic

pnpm install
pnpm -r lint
pnpm -r test
pnpm -r build
```

---

## 14. Definition of done

For any task:
- Code compiles.
- Tests pass.
- The feature is reachable in the UI (if user-facing).
- Errors are handled with a human-readable message.
- No new network calls, telemetry, or restricted models.
- The diff is focused; no unrelated refactors.

For Phase 0:
- The mock loop works end-to-end.
- No model downloads, no GPU, no TTS/SFX/video.
- The license registry and commercial gate are visible and tested.

---

## 15. Open decisions

Record these in `DECISIONS.md` when resolved:
1. Tauri vs Electron for packaging (Phase 8).
2. SQLModel vs SQLAlchemy 2.0 + Alembic after MVP.
3. Whether to ship a local LLM for lyrics enhancement, or call ACE-Step's `/format_input` only.
4. Whether "extend" uses ACE-Step `complete` (base model) or a stitch-and-crossfade approach.
5. Whether the Vocal Lab gets a real SVS backend or ships as a mock-backed experimental UI.
