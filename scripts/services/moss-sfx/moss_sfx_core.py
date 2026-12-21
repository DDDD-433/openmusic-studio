"""Core loader/generator for MOSS-SoundEffect-v2.0 on memory-constrained Windows hosts."""
from __future__ import annotations

import gc
import json
import math
import os
import sys
import time
from pathlib import Path

_COMMON = Path(__file__).resolve().parent.parent / "common"
if str(_COMMON) not in sys.path:
    sys.path.insert(0, str(_COMMON))

from runtime_paths import service_root  # noqa: E402
from verify_manifest import load_manifest, sha256_file, verify_tree  # noqa: E402

_SERVICE = "moss-sfx"
_REVISION = "e35df4d82fbe87fcd5d14e5d100e349c0c3c076d"
_REPO = "OpenMOSS-Team/MOSS-SoundEffect-v2.0"
_MANIFEST = Path(__file__).resolve().parent / "manifest.json"
_VAE_SHA256 = "07e6139ff33bd21ba8a7a7f40ed24aab13ac0d100cd686f8a9f3e03dc5251cb1"


def _expected_snapshot_dir() -> Path:
    hf = service_root(_SERVICE) / "hf-home"
    return (
        hf
        / "hub"
        / "models--OpenMOSS-Team--MOSS-SoundEffect-v2.0"
        / "snapshots"
        / _REVISION
    )


def _snapshot_dir() -> Path:
    expected = _expected_snapshot_dir().resolve()
    env = os.environ.get("MOSS_SFX_SNAPSHOT")
    if env:
        snap = Path(env).expanduser().resolve()
        if snap != expected:
            raise ValueError(
                f"MOSS_SFX_SNAPSHOT must equal the pinned snapshot path {expected}, got {snap}"
            )
        return snap
    return expected


SNAP = _snapshot_dir()
REVISION = _REVISION
REPO = _REPO


def rss_mib():
    import psutil

    return round(psutil.Process().memory_info().rss / 2**20, 1)


def _load_verified_dac(vae_path: Path) -> object:
    import torch
    from moss_soundeffect_v2.diffsynth.models.dac_vae import DAC

    got = sha256_file(vae_path)
    if got != _VAE_SHA256:
        raise RuntimeError(f"VAE sha256 mismatch before load: expected {_VAE_SHA256}, got {got}")
    checkpoint = torch.load(str(vae_path), map_location="cpu", weights_only=True)
    if not isinstance(checkpoint, dict) or "state_dict" not in checkpoint:
        raise RuntimeError("VAE checkpoint is not a tensor-only weights archive")
    dac = DAC(**checkpoint["metadata"]["kwargs"])
    dac.load_state_dict(checkpoint["state_dict"])
    return dac


def load_pipeline(device="cuda", log=print):
    """Assemble MossSoundEffectPipeline using the official component classes."""
    import torch

    if device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for MOSS SFX on this wrapper (no CPU path).")

    manifest = load_manifest(_MANIFEST)
    ok, errors = verify_tree(service_root(_SERVICE), manifest)
    if not ok:
        raise RuntimeError("manifest verification failed before load:\n" + "\n".join(errors))

    torch.set_default_dtype(torch.bfloat16)

    from moss_soundeffect_v2 import MossSoundEffectPipeline
    from moss_soundeffect_v2.diffsynth.models.dac_vae import DAC  # noqa: F401
    from moss_soundeffect_v2.diffsynth.models.qwen3_text_encoder import Qwen3TextEncoder
    from moss_soundeffect_v2.diffsynth.models.wan_audio_dit import WanAudioModel
    from moss_soundeffect_v2.diffsynth.pipelines.wan_audio import (
        WanAudioPipeline,
        _convert_hf_dit_state_dict,
    )
    from moss_soundeffect_v2.diffsynth.prompters import WanPrompter
    from safetensors import safe_open

    if not SNAP.is_dir():
        raise FileNotFoundError(
            f"MOSS weights snapshot not found at {SNAP}. "
            "Run scripts/services/moss-sfx/install.ps1 -DownloadWeights first."
        )

    t_start = time.perf_counter()
    info = {"order": [], "timings": {}}

    with open(SNAP / "model_index.json", encoding="utf-8") as f:
        index = json.load(f)
    with open(SNAP / "scheduler" / "scheduler_config.json", encoding="utf-8") as f:
        sched_cfg = json.load(f)
    with open(SNAP / "transformer" / "config.json", encoding="utf-8") as f:
        dit_cfg = json.load(f)

    t = time.perf_counter()
    dit = WanAudioModel(
        in_dim=dit_cfg["in_dim"],
        out_dim=dit_cfg["out_dim"],
        text_dim=dit_cfg["text_dim"],
        freq_dim=dit_cfg["freq_dim"],
        eps=dit_cfg["eps"],
        patch_size=tuple(dit_cfg["patch_size"]),
        has_image_input=dit_cfg["has_image_input"],
        dim=dit_cfg["dim"],
        ffn_dim=dit_cfg["ffn_dim"],
        num_heads=dit_cfg["num_heads"],
        num_layers=dit_cfg["num_layers"],
        vae_type=dit_cfg.get("vae_type", "dac"),
    )
    log(f"  DiT constructed rss={rss_mib()}MiB")
    path = SNAP / "transformer" / "diffusion_pytorch_model.safetensors"
    handle = safe_open(str(path), framework="pt", device="cpu")
    mapping = _convert_hf_dit_state_dict({k: k for k in handle.keys()})
    params = dict(dit.named_parameters())
    persistent = {n: b for n, b in dit.named_buffers() if n not in dit._non_persistent_buffers_set}
    targets = {**params, **persistent}
    missing = sorted(set(targets) - set(mapping))
    unexpected = sorted(set(mapping) - set(targets))
    if missing or unexpected:
        raise RuntimeError(f"DiT key mismatch missing={missing[:5]} unexpected={unexpected[:5]}")
    with torch.no_grad():
        for i, (new, old) in enumerate(mapping.items(), 1):
            tensor = handle.get_tensor(old)
            dst = targets[new]
            if tuple(dst.shape) != tuple(tensor.shape):
                raise RuntimeError(f"shape mismatch {new}")
            dst.data.copy_(tensor)
            del tensor
            if i % 200 == 0:
                log(f"    streamed {i}/{len(mapping)} rss={rss_mib()}MiB")
    del handle
    gc.collect()
    info["timings"]["dit_stream_seconds"] = round(time.perf_counter() - t, 2)
    info["order"].append("dit")
    log(f"  DiT streamed {info['timings']['dit_stream_seconds']}s rss={rss_mib()}MiB")

    t = time.perf_counter()
    text_encoder = Qwen3TextEncoder(str(SNAP / "text_encoder"), torch_dtype=torch.bfloat16)
    prompter = WanPrompter(tokenizer_path=str(SNAP / "tokenizer"))
    prompter.fetch_models(text_encoder)
    info["timings"]["text_encoder_seconds"] = round(time.perf_counter() - t, 2)
    info["order"].append("text_encoder")
    log(f"  text_encoder loaded {info['timings']['text_encoder_seconds']}s rss={rss_mib()}MiB")

    t = time.perf_counter()
    vae = _load_verified_dac(SNAP / "vae" / "vae_128d_48k.pth")
    info["timings"]["vae_seconds"] = round(time.perf_counter() - t, 2)
    info["order"].append("vae")
    log(f"  VAE loaded {info['timings']['vae_seconds']}s rss={rss_mib()}MiB")

    engine = WanAudioPipeline(
        device=device,
        torch_dtype=torch.bfloat16,
        flow_shift=sched_cfg.get("shift", 5.0),
    )
    engine.text_encoder = text_encoder
    engine.prompter = prompter
    engine.vae = vae
    engine.dit = dit
    engine.audio_latent_dim = dit_cfg["in_dim"]
    engine.num_samples_division_factor = vae.hop_length
    engine.dit_variant = index.get("dit_variant")

    pipe = MossSoundEffectPipeline(
        engine=engine,
        sample_rate=int(index.get("sample_rate", 48000)),
        max_inference_seconds=int(index.get("max_inference_seconds", 30)),
    )

    t = time.perf_counter()
    engine.text_encoder.to(device)
    engine.enable_cpu_offload()

    def _lmtd(self, model_names=None):
        if model_names is None:
            model_names = []
        if not self.vram_management_enabled:
            return
        for name, model in self.named_children():
            if name == "text_encoder":
                continue
            if name not in model_names:
                model.cpu()
        torch.cuda.empty_cache()
        for name, model in self.named_children():
            if name in model_names:
                model.to(self.device)

    WanAudioPipeline.load_models_to_device = _lmtd
    torch.cuda.synchronize()
    info["timings"]["cuda_setup_seconds"] = round(time.perf_counter() - t, 2)
    info["torch_allocated_mib"] = round(torch.cuda.memory_allocated() / 2**20)
    info["load_total_seconds"] = round(time.perf_counter() - t_start, 2)
    setup_s = info["timings"]["cuda_setup_seconds"]
    log(f"  CUDA setup {setup_s}s (text_encoder on {device}, offload enabled)")
    return pipe, info


def generate(
    pipe,
    prompt,
    seconds=10.0,
    steps=100,
    cfg_scale=4.0,
    seed=0,
    max_seconds=None,
    log=print,
):
    import torch

    if max_seconds is None:
        ceil_s = max(1, math.ceil(float(seconds)))
        max_seconds = int(min(pipe.max_inference_seconds, ceil_s))
    t = time.perf_counter()
    audio = pipe(
        prompt=prompt,
        seconds=seconds,
        num_inference_steps=steps,
        cfg_scale=cfg_scale,
        seed=seed,
        max_inference_seconds=max_seconds,
    )
    elapsed = time.perf_counter() - t
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA became unavailable during MOSS generation")
    free, total = torch.cuda.mem_get_info()
    stats = {
        "elapsed_seconds": round(elapsed, 2),
        "shape": list(audio.shape),
        "dtype": str(audio.dtype),
        "sample_rate": pipe.sample_rate,
        "max_inference_seconds": max_seconds,
        "torch_peak_mib": round(torch.cuda.max_memory_allocated() / 2**20),
        "gpu_free_mib": round(free / 2**20),
        "gpu_total_mib": round(total / 2**20),
    }
    wav = audio.detach().cpu().float()
    if wav.ndim == 3:
        wav = wav[0]
    return wav, stats