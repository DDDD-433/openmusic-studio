# Decisions

## Phase 8 decisions (2026-11-18)

- **v1.0 version decision (SPEC open decision resolved for the release):** the completed
  all-phases build is versioned **1.0.0** (the user's stated goal is a verified v1.0
  release). Bump `0.1.0` → `1.0.0` in `package.json` (root/web/desktop),
  `pyproject.toml`, and `electron-builder.yml` artifact names, recorded in the Phase 8
  rebuild provenance; the rebuild happens in the dedicated Phase 8 worktree from the
  bumped HEAD. The 0.1.0 artifacts remain preserved untouched (never ship old packages
  as new code; old hashes stay recorded in `docs/RELEASE-0.1.0.md`).

## Phase 3 decisions (2026-11-18)

- **Demucs license discrepancy vs PHASES.md:** PHASES.md Phase 3 says "Stem separation via
  Demucs (MIT)". That describes the CODE only. The pretrained `htdemucs` weights are NOT
  commercially cleared: the author states the weights' license "is not clear" and that
  they were provided only for scientific purposes (facebookresearch/demucs issue #327),
  and `htdemucs` was trained on MUSDB18-HQ (largely CC BY-NC-SA / educational-only) plus
  ~800 undocumented internal Meta songs. OpenMusic therefore registers Demucs as **Tier B
  restricted, `commercial_ok: false`, research-clarified**, with a license snapshot that
  intentionally blocks acceptance (no clean commercial license exists to archive). The
  app enforces the standard restricted + non-commercial gate before any stems job, never
  bundles Demucs or its weights, and never auto-downloads them. Audited 2026-11-18:
  `build/all-phases/AUDIT-P3-DEMUCS.md` (registry addition compliant; download within the
  mission's documented authorization chain, with the pre-existing-HF-token attachment
  disclosed as D-1).
- Stems are an optional external tool (like FFmpeg): PATH or `OPENMUSIC_DEMUCS_PATH`
  detected; missing → honest not-installed state with the research-only caveat in the
  install hint.

## Phase 0 decisions (2026-11-16)

- Generation is a deterministic local mock; model names describe future adapters, not installed weights.
- The supplied registry contains eight music records (four Tier A and four Tier B), although the phase plan says six. Records are metadata only; no model weights are included.
- Archived upstream license texts were not supplied. Eight marked placeholders are provided for offline inspection, not license acceptance; replace them with verified exact-checkpoint texts before shipping weights. Non-commercial use requires both enabling restricted models and disabling commercial mode.
- Luna maps to the host's GPT-6 Luna; OpenCode Go DeepSeek V4.1 Flash with max variant was attempted; its background session stalled and was interrupted. A Codex worker completed the backend. Work was isolated by worktree.
- Windows 0.1.0 packaging approved deviation from Tauri to Electron + electron-builder + PyInstaller: no Rust/Visual Studio build tools on the build host; UI served same-origin from the FastAPI sidecar; frontend remains shell-agnostic for a future macOS path. Builds are unsigned (SmartScreen expected). No telemetry, cloud, or weights; no claim of commercial readiness.

# Phase 2 decisions (2026-11-18)

- Batch generation is one `Generation` with multiple take `Asset`s (`metadata.variant` 0..n-1, primary first; `output_json` carries `asset_id` + `asset_ids`), not N generations — matches the upstream `batch_size` task shape and ACE Music's "takes per run" model; version tabs remain per-run. (API_CONTRACT §4.7.)
- SPEC open decision #4 (extend strategy) is resolved as: extend maps to ACE-Step `task_type=complete`, which upstream supports only with a base checkpoint. No `-base` checkpoint is configured in this build, so the acestep backend honestly refuses extend with a clear 409 and the UI disables the action with the "doesn't support extend" message; the mock backend implements extend by appending synthesized material (stitch approach) so the flow is demonstrable offline. If a base checkpoint is ever installed, the adapter's existing base-model guard lets it work without further changes.
- `DELETE /api/generations/{id}` also removes exports made from that version (files + rows + sidecars) — a deliberate cascade, truthfully disclosed in the delete modal copy ("its audio, takes, and export history are removed"); other versions keep their numbers and files.
- Repaint/extend/cover reuse the single-slot generation queue and the license/commercial gate of the project; source/reference audio paths are always validated `safe_path` assets inside the data dir.
