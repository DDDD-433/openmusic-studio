"""Loopback HTTP wrapper for Kokoro-82M (user-installed runtime only)."""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn

_COMMON = Path(__file__).resolve().parent.parent / "common"
if str(_COMMON) not in sys.path:
    sys.path.insert(0, str(_COMMON))

from runtime_paths import hf_home, service_root  # noqa: E402
from service_env import (  # noqa: E402
    apply_misaki_espeak_stub,
    assert_loopback_host,
    pin_hf_runtime,
    pin_hf_snapshot_ref,
)
from verify_manifest import load_manifest, verify_g2p_package, verify_tree  # noqa: E402

_SERVICE = "kokoro-tts"
REPO = "hexgrad/Kokoro-82M"
REVISION = "f3ff3571791e39611d31c381e3a41a3af07b4987"
VOICES = ("af_heart", "af_bella", "am_adam")
SAMPLE_RATE = 24000
_MANIFEST = Path(__file__).resolve().parent / "manifest.json"

_HF = hf_home(_SERVICE)
pin_hf_runtime(_HF, offline=True)
pin_hf_snapshot_ref(REPO, REVISION)

MAX_BODY = 1 << 20
TEXT_LIMIT = 10000
GEN_LOCK = threading.Lock()
STATE = {
    "ready": False,
    "load_seconds": None,
    "generations": 0,
    "busy": False,
    "load_error": None,
    "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    "pid": os.getpid(),
}


def load():
    manifest = load_manifest(_MANIFEST)
    ok, errors = verify_tree(service_root(_SERVICE), manifest)
    g2p_ok, g2p_errors = verify_g2p_package(service_root(_SERVICE), manifest)
    if not ok or not g2p_ok:
        raise RuntimeError(
            "manifest verification failed before load:\n" + "\n".join(errors + g2p_errors)
        )

    apply_misaki_espeak_stub()

    import torch
    from huggingface_hub import hf_hub_download
    from kokoro import KPipeline
    from kokoro.model import KModel

    t0 = time.perf_counter()
    config_path = hf_hub_download(REPO, "config.json", revision=REVISION)
    weights_path = hf_hub_download(REPO, "kokoro-v1_0.pth", revision=REVISION)
    model = KModel(repo_id=REPO, config=config_path, model=weights_path)
    pipe = KPipeline(lang_code="a", repo_id=REPO, model=model)
    pipe.model.eval()
    for voice in VOICES:
        voice_path = hf_hub_download(REPO, f"voices/{voice}.pt", revision=REVISION)
        pipe.voices[voice] = pipe.load_voice(voice_path)
    STATE["pipe"] = pipe
    STATE["load_seconds"] = round(time.perf_counter() - t0, 2)
    STATE["espeak_fallback"] = pipe.g2p.fallback is not None
    dll_loaded = False
    if os.name == "nt":
        import ctypes

        dll_loaded = bool(ctypes.windll.kernel32.GetModuleHandleW("espeak-ng.dll"))
    STATE["espeak_dll_loaded"] = dll_loaded
    STATE["phonemizer_loaded"] = "phonemizer" in sys.modules
    STATE["ready"] = True
    print(
        f"KOKORO_TTS_SERVER_READY pid={os.getpid()} port={PORT} "
        f"load_seconds={STATE['load_seconds']} torch={torch.__version__} "
        f"espeak_fallback={STATE['espeak_fallback']}",
        flush=True,
    )


def synthesize(text, voice, speed, seed):
    import numpy as np
    import soundfile as sf
    import torch

    pipe = STATE["pipe"]
    if seed is not None:
        torch.manual_seed(int(seed))
    t0 = time.perf_counter()
    chunks = []
    phoneme_parts = []
    for result in pipe(text, voice=voice, speed=speed):
        if result.output is None or result.output.audio is None:
            continue
        chunks.append(result.output.audio.detach().cpu().numpy())
        phoneme_parts.append(result.phonemes)
    if not chunks:
        raise ValueError("no audio produced (text yielded no speakable tokens)")
    audio = np.concatenate(chunks)
    elapsed = time.perf_counter() - t0
    buf = io.BytesIO()
    sf.write(buf, audio, SAMPLE_RATE, format="WAV", subtype="PCM_16")
    return buf.getvalue(), len(audio) / SAMPLE_RATE, elapsed, " | ".join(phoneme_parts)


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}", flush=True)

    def _json(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/health":
            self._json(404, {"error": "not found"})
            return
        if STATE.get("load_error"):
            self._json(503, {"status": "error", "error": STATE["load_error"], "loaded": False})
            return
        payload = {
            "status": "ok" if STATE["ready"] else "loading",
            "backend": "kokoro-82m",
            "repo": REPO,
            "revision": REVISION,
            "loaded": STATE["ready"],
            "busy": STATE["busy"],
            "voices": list(VOICES),
            "sample_rate": SAMPLE_RATE,
            "device": "cpu",
            "pid": STATE["pid"],
            "started": STATE["started"],
            "load_seconds": STATE["load_seconds"],
            "generations": STATE["generations"],
            "single_threaded_generate": True,
            "seedable": True,
            "espeak_fallback": STATE.get("espeak_fallback"),
            "espeak_dll_loaded": STATE.get("espeak_dll_loaded"),
            "phonemizer_loaded": STATE.get("phonemizer_loaded"),
            "offline": os.environ.get("HF_HUB_OFFLINE"),
        }
        self._json(200 if STATE["ready"] else 503, payload)

    def do_POST(self):
        if self.path != "/generate":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                self._json(400, {"error": "invalid body length"})
                return
            raw = json.loads(self.rfile.read(length))
            if not isinstance(raw, dict):
                raise TypeError("JSON body must be an object")
            req = raw
            text_val = req.get("text")
            if text_val is None or not str(text_val).strip():
                self._json(400, {"error": "text is required"})
                return
            text = str(text_val).strip()
            if len(text) > TEXT_LIMIT:
                self._json(400, {"error": f"text too long (max {TEXT_LIMIT} chars)"})
                return
            voice = str(req.get("voice", "af_heart")).strip()
            if voice not in VOICES:
                self._json(400, {"error": f"voice must be one of {list(VOICES)}"})
                return
            speed = float(req.get("speed", 1.0))
            if not (0.5 <= speed <= 2.0):
                self._json(400, {"error": "speed must be 0.5..2.0"})
                return
            seed_raw = req.get("seed", 0)
            seed = None if seed_raw is None else int(seed_raw)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self._json(400, {"error": f"bad request: {exc}"})
            return

        if not STATE["ready"]:
            detail = STATE.get("load_error") or "model still loading"
            self._json(503, {"error": detail})
            return
        if not GEN_LOCK.acquire(blocking=False):
            self._json(503, {"error": "busy"})
            return
        try:
            STATE["busy"] = True
            data, audio_seconds, elapsed, _phonemes = synthesize(text, voice, speed, seed)
            STATE["generations"] += 1
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Audio-Seconds", f"{audio_seconds:.3f}")
            self.send_header("X-Generation-Seconds", f"{elapsed:.3f}")
            self.send_header("X-Voice", voice)
            self.send_header("X-Seed", "none" if seed is None else str(seed))
            self.send_header("X-Sample-Rate", str(SAMPLE_RATE))
            self.end_headers()
            self.wfile.write(data)
        except Exception as exc:
            traceback.print_exc()
            try:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass
        finally:
            STATE["busy"] = False
            GEN_LOCK.release()


HOST = assert_loopback_host(
    os.environ.get("KOKORO_TTS_HOST", "127.0.0.1"),
    env_name="KOKORO_TTS_HOST",
)
PORT = int(os.environ.get("KOKORO_TTS_PORT", "8300"))


def _load_worker():
    try:
        load()
    except Exception as exc:
        traceback.print_exc()
        STATE["load_error"] = f"{type(exc).__name__}: {exc}"
        print("KOKORO_TTS_SERVER_FAILED", flush=True)


def main():
    print(f"Kokoro-82M TTS server pid={os.getpid()} binding {HOST}:{PORT}", flush=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    threading.Thread(target=_load_worker, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0 if STATE["ready"] and not STATE.get("load_error") else 2


if __name__ == "__main__":
    sys.exit(main())