# Real local services — MOSS SFX & Kokoro TTS (Windows)

OpenMusic Studio **never bundles** MOSS-SoundEffect, Kokoro, CUDA PyTorch, or model weights. Packaged builds use **mock** SFX by default and show an honest unavailable state for Kokoro when no loopback service is listening.

This document plus `scripts/services/**` is the reproducible path for a **fresh Windows user** who wants optional **Tier A (Apache-2.0)** local inference on loopback only.

Verified reference evidence (read-only, not committed): `build/phase5-sfx/` and `build/phase6-tts/` under the parent OpenMusic tree, summarized in `build/all-phases/worker-reports/P5-MOSS-INSTALL.md` and `P6-KOKORO-INSTALL.md`.

---

## 1. What you get

| Service | Model | License | Loopback | OpenMusic env |
|---------|-------|---------|----------|----------------|
| **MOSS SFX** | [MOSS-SoundEffect v2.0](https://huggingface.co/OpenMOSS-Team/MOSS-SoundEffect-v2.0) | Apache-2.0 | `127.0.0.1:8765` | `OPENMUSIC_SFX_BACKEND=moss`, `OPENMUSIC_MOSS_URL=http://127.0.0.1:8765` |
| **Kokoro TTS** | [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) | Apache-2.0 | `127.0.0.1:8300` | `OPENMUSIC_TTS_BACKEND=kokoro`, `OPENMUSIC_KOKORO_URL=http://127.0.0.1:8300` |

**Port note:** The OpenMusic API default for MOSS is `http://127.0.0.1:8765` (aligned with these scripts). Override only if you change `MOSS_SFX_PORT` / `OPENMUSIC_MOSS_URL`.

Endpoints (both services):

- `GET /health` — JSON status (`busy` is meaningful only when idle on single-threaded servers).
- `POST /generate` — JSON body → `audio/wav` (see per-service fields below).

---

## 2. Prerequisites

| Requirement | MOSS SFX | Kokoro TTS |
|-------------|----------|------------|
| **OS** | Windows 10/11 x64 | Same |
| **Python (via uv)** | 3.12 | 3.11 |
| **uv** | [astral-sh/uv](https://docs.astral.sh/uv/) on `PATH` | Same |
| **git** | For cloning [OpenMOSS/MOSS-TTS](https://github.com/OpenMOSS/MOSS-TTS) | Not required |
| **GPU** | NVIDIA CUDA (Phase 5 used RTX 4070 12 GB + CUDA 12.8 wheels) | CPU only (by design here) |
| **RAM / disk** | ~16 GB RAM tight; **~16 GiB** install footprint | ~1.5 GiB RAM at runtime; **~0.5 GiB** venv + ~330 MiB weights |
| **Network** | Fresh `scripts/services/moss-sfx/install.ps1` clones [OpenMOSS/MOSS-TTS](https://github.com/OpenMOSS/MOSS-TTS) from GitHub and installs Python/CUDA wheels via `uv` unless the runtime is pre-populated offline; pass `-DownloadWeights` to fetch ~10.5 GiB Hugging Face weights (sets `OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1` for the run) | `-DownloadWeights` for HF weights; **first** `install.ps1` also needs `OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1` for the pinned `en_core_web_sm` GitHub wheel |
| **HF token** | Not required (public weights; scripts force `token=False`) | Same |

No registry edits, no global pip installs, no paid APIs, no weights in the OpenMusic git repo.

---

## 3. Runtime layout (untracked)

All heavy artifacts live under a single parent directory:

```text
%OPENMUSIC_SERVICES_ROOT%     (optional; default: scripts/services/_runtime)
  moss-sfx/
    .venv/
    hf-home/
    MOSS-TTS/                 (shallow git clone)
  kokoro-tts/
    .venv/
    hf-home/
```

Set a stable location for repeat installs, for example:

```powershell
$env:OPENMUSIC_SERVICES_ROOT = "$env:USERPROFILE\.openmusic-services"
```

**Do not commit** `_runtime`, `.venv`, `hf-home`, or `MOSS-TTS` clones (they are created locally by `install.ps1`). Root `.gitignore` ignores `scripts/services/_runtime/` (including nested `hf-home` and `MOSS-TTS`).

---

## 4. Step-by-step — MOSS SoundEffect

From the OpenMusic repository root:

```powershell
cd scripts\services\moss-sfx

# 1) Venv + upstream code (no weights yet)
.\install.ps1

# 2) Optional: download weights + SHA-256 check against manifest.json
.\install.ps1 -DownloadWeights

# 3) Run service (loads GPU; may take 1–2 minutes first time)
.\start.ps1

# 4) Health (in another shell; allow long timeout while model loads)
.\health.ps1
```

**OpenMusic Studio** (dev or packaged API process environment):

```text
OPENMUSIC_SFX_BACKEND=moss
OPENMUSIC_MOSS_URL=http://127.0.0.1:8765
```

**Generate API smoke** (after `loaded: true`):

```powershell
curl.exe -s -X POST http://127.0.0.1:8765/generate `
  -H "Content-Type: application/json" `
  -d "{\"prompt\":\"Rain on a metal roof\",\"seconds\":5,\"steps\":50}" `
  -o moss-test.wav
```

### MOSS honest limitations

1. **Stock `from_pretrained` may crash** on ≤16 GB RAM Windows hosts (native access violation while loading the 5.66 GB fp32 DiT). The bundled `moss_sfx_core.py` uses the Phase 5 **lean loader** (stream DiT first, bf16, text encoder resident on GPU, stage offload for DiT/VAE).
2. **`torchcodec` has no Windows wheel** for the upstream `[torch-cu128]` extra; inference uses `soundfile` for WAV output instead (documented deviation).
3. **`TORCHDYNAMO_DISABLE=1`** is required on Windows (no official Triton).
4. **Single-threaded blocking `HTTPServer`** — model `load()` runs on the main thread before `serve_forever`; `/health` is not bound until load finishes and queues behind an in-flight `/generate` (Phase 5 CUDA thread-safety pattern).
5. Wrapper accepts **`seconds` 1..30** (OpenMusic API parity) with `ceil` latent sizing; long clips on ≤16 GB RAM may still OOM — Phase 5 machine policy.
6. CUDA **required**; CPU-only MOSS is not supported here.

Pinned weight revision and LFS SHA-256 sums: `scripts/services/moss-sfx/manifest.json`.

---

## 5. Step-by-step — Kokoro TTS

```powershell
cd scripts\services\kokoro-tts

# First install needs network consent (PyPI + pinned en_core_web_sm wheel) unless the venv already exists:
$env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD = '1'
.\install.ps1
.\install.ps1 -DownloadWeights   # optional; also fetches default voices (sets consent for the script run)

.\start.ps1
.\health.ps1
```

**OpenMusic Studio:**

```text
OPENMUSIC_TTS_BACKEND=kokoro
OPENMUSIC_KOKORO_URL=http://127.0.0.1:8300
```

**Generate smoke:**

```powershell
'{"text":"Hello from Kokoro.","voice":"af_heart","speed":1.0,"seed":0}' |
  Set-Content body.json -Encoding ascii
curl.exe -s -X POST http://127.0.0.1:8300/generate `
  -H "Content-Type: application/json" --data-binary "@body.json" -o kokoro-test.wav
```

### Kokoro honest limitations

1. **`misaki[en]`** may install **GPLv3** `espeakng-loader` / `phonemizer-fork` into the **untracked venv only**. OpenMusic must never bundle that venv. Both `kokoro_tts_server.py` and `download_weights.py` **stub** `misaki.espeak` so **no espeak DLL is loaded** at runtime or during weight fetch (`espeak_dll_loaded: false` in `/health`).
2. **LGPL transitives:** `num2words` (misaki) and `soxr` (MOSS venv) stay in isolated venvs — not redistributed with OpenMusic installers.
3. **`en_core_web_sm` 3.8.0** installs from a **pinned GitHub wheel** during `install.ps1` when `OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1`; verified via `installed_manifest_sha256` in `manifest.json` (Phase 6 digest).
4. **Out-of-dictionary words** may be skipped (silent) without espeak fallback.
5. **Threading HTTPServer** — `/health` responds during generation; only one `/generate` at a time.
6. **CPU** path only in these scripts (no CUDA torch download).
7. **`text` up to 10,000 chars** to match the OpenMusic API schema.

Pinned revision and voice checksums: `scripts/services/kokoro-tts/manifest.json`.

---

## 6. Integrity checks

After download, install scripts call:

```text
scripts/services/common/verify_manifest.py <manifest.json> <runtime_root>
```

Re-run manually anytime:

```powershell
$root = "$env:USERPROFILE\.openmusic-services\moss-sfx"   # example
python scripts\services\common\verify_manifest.py `
  scripts\services\moss-sfx\manifest.json $root
```

Downloads refuse to start unless:

```text
OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1
```

(`install.ps1 -DownloadWeights` sets `OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1` for the full script run (venv, spaCy wheel, and weight download) and restores your prior shell value in `finally`. Kokoro's first `install.ps1` **fail-fast checks consent before `uv venv` / `uv pip install`** when the pinned `en_core_web_sm` package is missing.)

HF credential hygiene (same as Phase 5/6):

- `HF_HOME` under each service runtime
- `HF_HUB_DISABLE_IMPLICIT_TOKEN=1`
- Explicit `token=False` on Hub calls
- Your global `~/.cache/huggingface/token` is **not** used when these env vars are set

---

## 7. Offline verification (developers)

No GPU, no network:

```powershell
cd scripts\services
.\verify-offline.ps1
```

Or:

```powershell
python scripts\services\tests\test_offline.py
```

This validates PowerShell parse, Python `ast` parse, manifest JSON, download guards, and default ports.

---

## 8. Blockers reported honestly

| Blocker | Impact | Workaround in these scripts |
|---------|--------|------------------------------|
| No NVIDIA GPU / CUDA | MOSS cannot run | Use mock SFX in Studio |
| &lt; ~16 GB RAM + heavy browser load | MOSS load may AV/OOM | Close other apps; lean loader still needs headroom |
| No uv / git | Install scripts stop early | Install tools from official sites |
| Corporate proxy / HF rate limits | Download fails | Retry; no mirror bundled |
| `OPENMUSIC_ALLOW_NETWORK_DOWNLOAD` not set | Kokoro first install or weight download refused | Set env to `1` or pass `-DownloadWeights` before install |
| Want espeak OOD pronunciation | Kokoro wrapper disables GPL fallback | Pre-normalize text or accept skips |
| Live MOSS GPU not verified on your hardware | Load/generate may OOM/AV on ≤16 GB RAM | Run `start.ps1` + `health.ps1` on target GPU; long clips use `seconds` up to 30 |

---

## 9. Relationship to the shipped app

- Release notes: [`docs/RELEASE-1.0.0.md`](RELEASE-1.0.0.md) §4–5.
- Adapters: `apps/api/src/openmusic/backends/sfx_moss.py`, `tts_kokoro.py`.
- License snapshots (placeholders): `models/licenses/moss-sfx-2.0-Apache-2.0.txt`, `kokoro-82m-Apache-2.0.txt`.

OpenMusic installers **do not** start these services. You run `start.ps1` yourself and point the API env vars at loopback.

---

## Report

**Scope:** Reproducible Windows setup for optional MOSS SFX and Kokoro TTS loopback services.

**Files added:** `scripts/services/**`, `docs/REAL-SERVICES.md`.

**Tests run:** `scripts/services/verify-offline.ps1` (expected PASS offline).

**Known gaps:** **Live MOSS CUDA load/inference** (including `seconds` above 10 up to 30) and **live Kokoro `POST /generate`** on end-user hardware remain **release gates** — not satisfied by offline script tests alone. A fresh user must run `install.ps1 -DownloadWeights` and `start.ps1` on their machine.

**Suggested next step:** Terra merge after review once live GPU/CPU smoke passes on the target host.