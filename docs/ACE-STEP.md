# ACE-Step setup

ACE-Step is a separate application. OpenMusic does not install it, download weights, or use a cloud fallback. The ACE-Step project notes that its own first launch can download models; inspect the checkpoint and its license and decide whether to download before starting it. OpenMusic's license snapshots are still incomplete placeholders and must be verified before shipping weights.

Follow the [official installation guide](https://github.com/ace-step/ACE-Step-1.5) for the current platform and hardware instructions. In a separate directory, with Git, Python 3.11–3.12 and `uv` installed:

```sh
git clone https://github.com/ace-step/ACE-Step-1.5.git
cd ACE-Step-1.5
uv sync
uv run acestep-api
```

These commands work in Windows PowerShell, macOS, and Linux subject to the upstream hardware instructions. Upstream also provides `start_api_server.bat` on Windows, `start_api_server.sh` on Linux, and `start_api_server_macos.sh` on macOS; those scripts may install dependencies or download models. AMD ROCm on Windows requires Python 3.12 according to the upstream guide. The default API URL is `http://127.0.0.1:8001`. Check availability without downloading anything:

```sh
uv run python scripts/check-backends.py
```

In a second terminal in OpenMusic's directory, choose the backend explicitly. PowerShell:

```powershell
$env:OPENMUSIC_MUSIC_BACKEND = 'acestep'
$env:ACESTEP_API_URL = 'http://127.0.0.1:8001'
pnpm dev
```

macOS/Linux:

```sh
OPENMUSIC_MUSIC_BACKEND=acestep ACESTEP_API_URL=http://127.0.0.1:8001 pnpm dev
```

OpenMusic only permits a loopback ACE-Step server. If the server is not running, generation fails with a visible error; it does not switch to mock. For development without ACE-Step, select `OPENMUSIC_MUSIC_BACKEND=mock` or leave it unset before starting `pnpm dev`.

## LoRA dataset staging

ACE-Step only accepts training directories under its own working directory (`_SAFE_ROOT`). For LoRA dataset staging, set `OPENMUSIC_ACESTEP_WORKDIR` (alias `ACESTEP_WORKDIR`) to the directory where you run `uv run acestep-api` (your ACE-Step checkout). OpenMusic stages datasets under `<OPENMUSIC_ACESTEP_WORKDIR>/.openmusic-lora/`. Without it, staging defaults to `OPENMUSIC_DATA_DIR/lora`, which fails if your data directory is outside the ACE-Step tree.

## Model and memory guidance

The upstream guide lists 2B turbo with CPU offload/quantization for up to 6 GB VRAM, 2B turbo with a 0.6B language model for 6–8 GB, and turbo/SFT with 0.6B–1.7B language models for 8–16 GB. XL requires at least 12 GB with offload and quantization; 20 GB or more is recommended without offload. Requirements depend on duration, precision, device, and server configuration. Consult the [upstream model and hardware table](https://github.com/ace-step/ACE-Step-1.5#-hardware-requirements) before selecting a checkpoint. OpenMusic's standard ACE-Step choice uses the server default; XL requests `acestep-v15-xl-turbo`. Base checkpoints support complete/extend, but turbo and SFT do not.

ACE-Step has no documented cancellation endpoint. Cancel stops OpenMusic polling and marks the local generation cancelled; the upstream job may continue consuming resources. Progress for real jobs is an estimate, not a diffusion-step percentage. WAV export remains local and includes a provenance sidecar.

## LoRA training hardware and safety

The built-in HTTP trainer casts the 2B turbo decoder to **fp32** for training (~6 GiB of weights alone). Upstream documents **16 GB VRAM minimum** and **20 GB+ recommended** for full LoRA runs. **LoKr** can converge faster but does **not** reduce peak VRAM compared with LoRA.

On a **12 GB GPU**, OpenMusic can still stage and preprocess datasets while ACE-Step is running, but reliable full-length (e.g. 4-minute) LoRA training is not supported. Only **experimental** short-clip (≤60 s) runs with `train_batch_size=1`, low rank, and one epoch are reasonable smoke checks. For heavier training on 12 GB, stop ACE-Step and use the upstream Side-Step `training_v2` CLI instead.

OpenMusic rejects training starts when ACE-Step reports a non-turbo checkpoint (`loaded_model` contains XL, base, or SFT). **INT8-quantized** DiT weights also block training — restart ACE-Step without quantization. If training fails with CUDA OOM, trim clip length, keep batch size at 1, close other GPU apps, or move to a 16 GB+ card.
