# Phase Plan — Music First

Each phase ends with a gate. Do not start the next phase until the gate passes. At each gate, Codex stops and reports evidence.

---

## Phase 0 — Music skeleton + mock generation

**Goal:** the app runs end-to-end with a mock music backend. No GPU, no model downloads.

### Tasks
1. Create the repo layout, `pyproject.toml`, `package.json`, `pnpm-workspace.yaml`.
2. FastAPI app + SQLite + `Project`/`Song`/`Generation`/`Asset` tables.
3. In-process async job queue.
4. Mock music backend that writes valid WAVs and streams progress.
5. API: health/system/models/licenses, projects CRUD, songs CRUD, generations create/get/events/cancel, assets file, exports.
6. React shell: Studio, Song workspace, Library, Models, Settings.
7. `models/registry.json` with six music entries and license snapshots.
8. `scripts/dev.ps1`, `scripts/check.ps1`, README.
9. Pytest tests + Playwright smoke test.

### Acceptance
- `uv sync` and `pnpm install` succeed.
- `uv run pytest -q`, `uv run ruff check .`, `pnpm -r build` pass.
- In the browser: create project → create song → generate mock audio → play → switch version → export.
- `GET /api/health` reports `music: "mock"`.
- No network calls except localhost; no model downloads; no GPU.
- No TTS/SFX/video routes or screens.

### Demo script
1. Open app.
2. Create project "Demo".
3. Studio → prompt "warm indie pop with acoustic guitar" → Generate.
4. Watch progress 0→100.
5. Song workspace plays the mock WAV.
6. Create V2 with a different seed.
7. Switch V1/V2.
8. Export WAV; verify sidecar JSON.

---

## Phase 1 — Real ACE-Step generation

**Goal:** generate a real song locally through ACE-Step, with graceful fallback.

### Tasks
1. Implement `AcestepBackend` against `acestep-api` (`http://127.0.0.1:8001`).
2. `scripts/check-backends.py` reports availability + install instructions.
3. UI "backend not available" state with a link to ACE-Step docs.
4. Map Studio controls to ACE-Step fields (prompt, lyrics, instrumental, duration, seed, model, thinking).
5. Poll `/query_result`, download `/v1/audio`, copy seed/metadata.
6. Integration test skipped unless `ACESTEP_API_URL` is reachable.
7. Fake-server tests using `httpx.MockTransport`.
8. Document ACE-Step install/run for Windows/macOS/Linux.

### Acceptance
- With ACE-Step running, a 10–30 s song succeeds, plays, and exports.
- With ACE-Step stopped, the app shows a clear message and still works in mock mode for development.
- Cancel stops polling and marks the job cancelled; the UI says the upstream task may continue.
- No model weights are committed.

### Notes
- ACE-Step has no documented cancel endpoint. Do not invent one.
- Progress is estimated from status + `/v1/stats` average job time. Label stages honestly.

---

## Phase 2 — Song workspace (ACE Music-like)

**Goal:** make a generated song feel like a song, not a one-shot demo.

### Tasks
1. Version tabs with seed/model metadata; create variation.
2. Lyrics editor with section tags and a "regenerate lyrics" stub.
3. Waveform region selection → **Repaint**.
4. **Extend** by N seconds (backend-dependent).
5. **Cover** from a reference asset.
6. Batch generation (2–8 variants) with a result picker.
7. Per-version rename/favorite/delete.
8. Provenance sidecar on export.

### Acceptance
- A song has ≥3 versions; switching updates player and metadata.
- Repaint changes only the selected region (or documents the backend limitation).
- Extend adds the requested duration without breaking playback.
- Cover produces a new version from a reference track.
- Batch generation returns multiple selectable results.

### Backend mapping
- Repaint: `task_type=repaint`, `src_audio_path`, `repainting_start/end`, `chunk_mask_mode=explicit`.
- Cover: `task_type=cover`, `src_audio_path`, `audio_cover_strength`.
- Extend: `task_type=complete` (base model only). If unsupported, disable with a clear message.

---

## Phase 3 — Library, presets, personas, LoRA, stems

**Goal:** the production layer around generation.

### Tasks
1. Presets: save/load style prompts, lyric templates, generation settings.
2. Personas: named bundle of model + seed + prompt + reference audio.
3. LoRA training UI: select 8–20 songs, choose LoRA/LoKr, start training, show progress/logs.
4. Stem separation via Demucs (MIT); clear "install Demucs" path.
5. Export WAV/MP3/FLAC, stems, `NOTICE`, provenance JSON.
6. Library filters and search.

### Acceptance
- A preset reproduces the same style on a new song.
- A persona is selectable in Studio.
- LoRA training starts and reports progress, or is clearly marked "backend not installed" with instructions.
- Stems export as separate files.

### Notes
- ACE-Step exposes training endpoints `/v1/training/start` and `/v1/training/start_lokr`; use them if available.
- Do not bundle Demucs weights; download on demand.

---

## Phase 4 — Vocal Lab (ACE Studio-inspired, experimental)

**Goal:** a simplified MIDI + lyrics vocal workflow, clearly marked experimental.

### Tasks
1. Import MIDI or draw notes in a simple piano roll.
2. Lyrics per note with automatic syllable splitting.
3. Voice picker (preset voices; reference-audio cloning).
4. Generate a vocal track aligned to the instrumental.
5. Basic per-note controls: pitch, vibrato, gain.
6. Playback with the instrumental; export vocal stem.
7. `VocalBackend` protocol with a mock implementation first.

### Acceptance
- A 4-bar MIDI + lyrics generates a playable vocal stem (mock or real).
- The vocal aligns with the instrumental at the correct tempo.
- The UI labels the feature as experimental.
- No proprietary ACE Studio code/assets are used.
- A real backend is integrated only if its license is approved.

### Note
Do not promise a full ACE Studio clone. If no permissive SVS backend is viable, ship the UI with a mock and document the gap.

---

## Phase 5 — SFX

- MOSS-SoundEffect v2.0 (Apache-2.0) default.
- Stable Audio 3 Small SFX (Tier B).
- SFX library, prompt-to-SFX, duration control, export.
- License gating applies.

---

## Phase 6 — TTS narration

- Kokoro (Apache-2.0) default.
- Qwen3-TTS for cloning; MOSS-TTS for long-form; Chatterbox for multilingual.
- Script editor, per-sentence preview, SRT/VTT, WAV/MP3.
- Consent + watermark/provenance.
- EU AI Act Article 50 disclosure support.

---

## Phase 7 — Video assembly

- Image/video + narration + music bed + SFX → MP4 via FFmpeg.
- Ducking, loudness normalization, provenance sidecar.
- If FFmpeg is missing, disable with instructions.

---

## Phase 8 — Packaging

- Tauri v2 wrapper, Python sidecar, first-run setup.
- FFmpeg check, model download suggestions.
- Crash logs, diagnostics, About/licenses.
- Windows installer; macOS/Linux best-effort.

---

## Phase gate report format

```md
## Phase N report
- What works:
- What is mocked:
- Exact commands to run:
- Test output:
- Decisions:
- Blockers:
- Recommended next step:
```

## Rules
- Do not skip gates.
- Do not build later-phase screens early.
- Do not download models during Phase 0.
- Do not add Tier B models to the default build.
- If a backend is missing, degrade gracefully and document it.
