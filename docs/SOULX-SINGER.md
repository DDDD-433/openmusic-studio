# SoulX-Singer Local Singing Backend Core (Windows, Optional External Service)

OpenMusic Studio **never bundles** SoulX-Singer weights, **never ships** preset reference voices, **never downloads** checkpoints automatically, and **never falls back silently** to `MockVocalBackend`.

This document covers the isolated real singing backend core ([`apps/api/src/openmusic/backends/vocal_soulx.py`](../apps/api/src/openmusic/backends/vocal_soulx.py)), its companion local loopback service ([`scripts/services/soulx/`](../scripts/services/soulx/)), verified licensing and Windows constraints, and the remaining integration gaps before end-to-end UI use.

---

## 1. Architecture Overview

```text
OpenMusic Caller / Future API Wiring            User-Installed Local Service (127.0.0.1:8400)
┌──────────────────────────────────────┐          ┌───────────────────────────────────────────┐
│ SoulxVocalBackend                    │          │ soulx_vocal_server.py (isolated py3.10)   │
│  ├─ Same-origin + loopback check     │          │  ├─ GET  /health -> status, voices=[],    │
│  ├─ Strict non-mock consent check    │  HTTP    │  │    requires_reference, requires_transcript│
│  ├─ Data-dir + WAV bounds (<=32 MiB) │ ───────► │  └─ POST /synthesize (multipart WAV+JSON) │
│  ├─ Score mapper (MIDI + lyrics/G2P) │ loopback │       ├─ librosa.yin + energy VAD F0/RMS  │
│  └─ Gain envelope + atomic .part WAV │ ◄─────── │       ├─ Transcript -> prompt_meta align  │
└──────────────────────────────────────┘  24 kHz  │       └─ SoulXSinger (model.pt, score)    │
                                           WAV    └───────────────────────────────────────────┘
```

- **Dry reference + required transcript:** `SoulX-Singer` is an in-context zero-shot singing synthesis model. Every synthesis call requires a **user-provided, explicitly consented dry solo vocal WAV** (`1.5–30.0 s`, `<= 32 MiB`) and a **matching transcript** (`<= 2000` chars).
- **No shipped voices:** OpenMusic ships **zero** reference voice clips (`voices: []`). Upstream `example/audio/*` contains commercial pop lyrics and `SoulX-Singer-Eval-Dataset` is `CC BY-NC 4.0`; neither is shipped or referenced.
- **Missing reference = unavailable:** Calling `SoulxVocalBackend` without a valid dry reference WAV or transcript classifies the backend as `status="unavailable"` (`SoulxReferenceUnavailableError` / `is_available() == False`), with zero silent mock fallback.

---

## 2. Independent Upstream Verification & Licensing

Verified directly against the pinned official upstream repositories (weights were **not** downloaded during verification):

| Component | Pinned Source & Revision | License | Notes |
|---|---|---|---|
| **SoulX-Singer code** | `https://github.com/Soul-AILab/SoulX-Singer.git` @ `81aeb3ae772c70093c3de74dc23c92d983801ae4` | **Apache-2.0** | Core `SoulXSinger`, `DataProcessor`, `phone_set.json` (`44,629 B`, SHA-256 `1f28c4fdf8e9b68af42ef706b92b7fa86eb857555610ba271d84148776d5c3b8`) |
| **SoulX-Singer weights** | `https://huggingface.co/Soul-AILab/SoulX-Singer` @ `40493ad90286056c7a9095035164434a79daa8c9` | **Apache-2.0** | `model.pt` (`2,818,092,278 B` / `2.62 GiB`, SHA-256 `447eaf41f91a6b6659d55e9ec3c9b809221724fb8592aebaec35a23751a5b500`) + `config.yaml` (`579 B`, SHA-256 `d164c978dde6f57e1075bc21ef5f9b7b27895267f35b735cebe863418492be38`) |
| **G2P & DSP stack** | PyPI pinned in [`manifest.json`](../scripts/services/soulx/manifest.json) | Apache-2.0 / MIT / BSD / ISC | `g2p_en==2.1.0` (Apache-2.0, installed `--no-deps` so unused GPL `distance==0.1.3` is excluded), `g2pM==0.1.2.5` (Apache-2.0), `ToJyutping==3.2.0` (BSD-2-Clause), `nltk==3.9.2` (Apache-2.0), `inflect==7.6.0` (MIT), `librosa==0.11.0` (ISC), `soundfile==0.13.1` (BSD-3-Clause), `transformers==4.41.2` (Apache-2.0) |

### Excluded Upstream Components (Do Not Install or Ship)

- **`SoulX-Singer-Preprocess`** (`83dc50289d22a81b1e9998f5b9e111aef7c1fdcd`) is **intentionally excluded**:
  - `anvuew/dereverb_mel_band_roformer` is **GPL-3.0**.
  - `becruily/mel-band-roformer-karaoke` carries **no formal license** (`cardData=None`).
  - `praat-parselmouth` is **GPL-3.0**.
  - `nemo_toolkit==2.6.1`, `funasr`, `webrtcvad`, and `pyworld` introduce Windows build failures and `torch`/`transformers` dependency conflicts.
- **`distance==0.1.3`** (GPL, listed in `g2p_en`'s metadata but unused in `g2p_en` source) is excluded by installing `g2p_en==2.1.0` with `--no-deps` alongside `nltk`, `inflect`, and `numpy`.
- **`soxr`** (`LGPL-2.1-or-later`, transitive via `librosa`) remains strictly inside the user's isolated external `.venv` and is never bundled in OpenMusic installers.

### Training-Data Provenance Caveat

Upstream states SoulX-Singer was trained on 42,000+ hours of singing audio without disclosing per-track commercial rights clearance. **Do not claim commercial indemnity** for model outputs; users must verify rights, vocal consent, distributor rules, and **EU AI Act Article 50** synthetic-singing disclosures.

---

## 3. Verified Windows & Model Constraints

1. **Transformers version pin (`transformers==4.41.2`):** Upstream `soulxsinger/models/modules/llama.py` invokes `LlamaConfig(0, 256, 1024, 1, 1)` positionally, which fails on `transformers>=5.x` (upstream Issues `#21` / `#41`).
2. **Attention dispatch (`LlamaSdpaAttention`):** Upstream `DiffLlama` layers default to eager `LlamaAttention` (`~2.71 GB` peak VRAM, `RTF ~0.66` on T4 per PR `#45`). `soulx_core.py` swaps layers to `LlamaSdpaAttention` in-memory without changing weights (matching `transformers==4.41.2`'s 3-tuple attention return), reducing memory pressure (~1.63 GB on T4) and removing any need for `sageattention` on Windows.
3. **Audio I/O (`soundfile` + `scipy==1.12.0`):** `soulx_core.py` replaces `torchaudio.load` with `soundfile.read` + `torchaudio.functional.resample` to avoid `torchcodec` Windows wheel issues, and pins `scipy==1.12.0` (plus a runtime `scipy.signal.cosine` alias) for `vocoder.py`.
4. **Offline NLTK hygiene:** `g2p_en` attempts `nltk.download(...)` at import time if `cmudict` or `averaged_perceptron_tagger` is missing. `install.ps1 -DownloadWeights` pre-fetches NLTK corpora into the isolated service directory, and `soulx_core.py` blocks runtime `nltk.download()` calls so runtime inference stays 100% offline.
5. **Key preservation (`auto_shift=False`):** Upstream `SoulXSinger.infer(..., auto_shift=True)` shifts **both** `pt_note_pitch` and `gt_note_pitch` (`soulxsinger.py:350`), which pulls Vocal Lab outputs out of key relative to `align_to_asset_id`. OpenMusic's adapter defaults to `auto_shift=False` and `pitch_shift=0`.
6. **Score length & segmentation:** `DiffLlama` has `max_position_embeddings=4096` frames (`81.92 s` at `50 Hz`, shared across prompt + target). `build_soulx_score_segments` splits timelines at `<= 28.0 s` boundaries and caps total timeline at `600 s` / `512` notes.

---

## 4. User-Invoked Setup (No Weights Downloaded Automatically)

All artifacts live in an untracked directory (`$env:OPENMUSIC_SERVICES_ROOT\soulx` or `scripts/services/_runtime/soulx`).

Prerequisites on Windows 10/11 x64:
- `uv` on `PATH` and `git` on `PATH`
- NVIDIA GPU with CUDA drivers (RTX 4070 12 GB fits `--fp16` comfortably; CPU fallback is supported only for debugging and is very slow)

```powershell
cd scripts\services\soulx

# 1. Create isolated Python 3.10 .venv, clone pinned SoulX-Singer commit, install permissive deps:
.\install.ps1

# 2. Fetch pinned Apache-2.0 weights (~2.65 GiB, token=False) + offline NLTK lexicons + verify SHA-256:
.\install.ps1 -DownloadWeights

# 3. Start the loopback-only server on 127.0.0.1:8400 (HF_HUB_OFFLINE=1, TORCHDYNAMO_DISABLE=1):
.\start.ps1

# 4. In a second terminal, probe readiness:
.\health.ps1
```

Optional environment variables:
- `OPENMUSIC_SERVICES_ROOT` — custom parent folder for `.venv`, `hf-home`, `SoulX-Singer`, `nltk_data`.
- `OPENMUSIC_VOCAL_URL` / `SOULX_PORT` — loopback service origin/port (default `http://127.0.0.1:8400`).
- `SOULX_FP16=0` — disable FP16 if testing on CPU.

Security & credential hygiene:
- Weight download refuses to run unless `OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1` (scoped only to `-DownloadWeights`).
- `HF_HUB_DISABLE_IMPLICIT_TOKEN=1`, `token=False`, and clearing `HF_TOKEN` / `HUGGING_FACE_HUB_TOKEN` / `HUGGINGFACEHUB_API_TOKEN` ensure no user Hugging Face token is transmitted.
- Server binds loopback only (`127.0.0.1` / `::1` / `localhost`) and rejects cross-origin browser `Origin` or non-loopback `Host` headers (`403`).
- Backend sends `reference_audio` bytes via bounded multipart upload (`<= 32 MiB`, `follow_redirects=False`, `trust_env=False`); the external server never reads arbitrary host paths from HTTP requests.

---

## 5. Consent, Bounds & Integration Contract

- **Strict non-mock consent:** `SoulxVocalBackend` rejects missing, unconfirmed, or mock-preview (`VOCAL_CLONE_CONSENT_STATEMENT`) consent with `SoulxConsentError`. Callers must supply `VOCAL_CLONE_REAL_CONSENT_STATEMENT`:
  > *"I confirm I own or have explicit written permission from the vocalist to synthesize singing with this reference voice, and I accept responsibility for applicable rights and AI disclosure obligations."*
- **Same-origin helper:** `assert_same_origin_headers(origin, host, scheme=...)` enforces OpenMusic's loopback same-origin policy before synthesis.
- **No fake progress:** `SoulxVocalBackend` reports only factual stage transitions (`0 connecting`, `5 synthesizing`, `95 writing`, `100 done`) — never synthetic percentage timers.
- **Atomic writes & path bounds:** Reference and output paths must resolve inside `OPENMUSIC_DATA_DIR` (or explicit `allowed_root`). Outputs write via `.wav.part` and clean up on error or cancellation.

---

## 6. Known Gaps & Remaining Integration Blockers

Because this isolated core task owns only `vocal_soulx.py`, `test_vocal_soulx.py`, `scripts/services/soulx/**`, and `docs/SOULX-SINGER.md`, the following items are **explicitly incomplete** and must be wired/verified in follow-up integration tasks before claiming end-to-end user readiness:

1. **Missing API & consent wiring in `main.py` / `vocal.py`:**
   - `apps/api/src/openmusic/main.py` still hardcodes `make_vocal_backend()` to `MockVocalBackend`, restricts `GET /api/vocal/voices` and `POST /api/songs/{id}/vocal` to `MOCK_VOICE_PRESETS`, and checks `VOCAL_CLONE_CONSENT_STATEMENT` (mock preview text).
   - `VocalRenderCreate` / `VocalRequest` do not yet carry `reference_transcript`, `reference_language`, or real-cloning consent flags in the public FastAPI schema.
   - `models/registry.json`, `models/licenses/`, `NOTICE.txt` Article 50 vocal entries, and `apps/web/src/features/vocal/` UI controls are not wired yet.
2. **No shipped voices:** `GET /health` returns `voices: []`. Users must supply their own dry solo vocal WAV + transcript (and must extract dry stems first if starting from a full mix, using MIT ACE-Step `extract` or user-enabled Tier B separation).
3. **Runtime setup not yet executed:** `scripts/services/soulx/install.ps1 -DownloadWeights` was not run during this task (no weights downloaded).
4. **Live RTX 4070 GPU test not yet executed:** All tests in `apps/api/tests/test_vocal_soulx.py` run offline using synthetic WAVs, `httpx.MockTransport`, and a fake-engine loopback `ThreadingHTTPServer`. Live synthesis quality, VRAM footprint, and real `model.pt` latency on Windows RTX 4070 remain unverified until a user/QA run executes `install.ps1 -DownloadWeights`, `start.ps1`, and live synthesis.
5. **Model feature limits:** Supported languages are English (`g2p_en`), Mandarin (`g2pM`), and Cantonese (`ToJyutping`) only; monophonic lead only; `per_note.vibrato` and `vibrato_rate` have no `score`-mode controls (`vibrato_ignored: true` in metadata); `per_note.pitch_shift` is rounded to integer semitones; transcript alignment relies on RMS/YIN active-island distribution (clean single-phrase dry references recommended).
