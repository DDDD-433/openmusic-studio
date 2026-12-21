"""Loopback HTTP wrapper for MOSS-SoundEffect-v2.0 (user-installed runtime only)."""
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

_SCRIPT_DIR = Path(__file__).resolve().parent
_COMMON = _SCRIPT_DIR.parent / "common"
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))
if str(_COMMON) not in sys.path:
    sys.path.insert(0, str(_COMMON))

from runtime_paths import hf_home  # noqa: E402
from service_env import assert_loopback_host, pin_hf_runtime  # noqa: E402

_SERVICE = "moss-sfx"
_REVISION = "e35df4d82fbe87fcd5d14e5d100e349c0c3c076d"

pin_hf_runtime(hf_home(_SERVICE), offline=True)
os.environ["TORCHDYNAMO_DISABLE"] = os.environ.get("TORCHDYNAMO_DISABLE", "1")

MAX_BODY = 1 << 20
PROMPT_LIMIT = 10000
GEN_LOCK = threading.Lock()
STATE = {
    "ready": False,
    "load_seconds": None,
    "load_info": None,
    "generations": 0,
    "busy": False,
    "load_error": None,
    "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    "pid": os.getpid(),
}


def load():
    from moss_sfx_core import load_pipeline

    t0 = time.perf_counter()
    pipe, info = load_pipeline(log=lambda m: print(m, flush=True))
    STATE["pipe"] = pipe
    STATE["load_seconds"] = round(time.perf_counter() - t0, 2)
    STATE["load_info"] = info
    STATE["ready"] = True
    print(
        f"MOSS_SFX_SERVER_READY pid={os.getpid()} port={PORT} "
        f"load_seconds={STATE['load_seconds']}",
        flush=True,
    )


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
        pipe = STATE.get("pipe")
        if STATE.get("load_error"):
            self._json(
                503,
                {
                    "status": "error",
                    "error": STATE["load_error"],
                    "loaded": False,
                },
            )
            return
        payload = {
            "status": "ok" if STATE["ready"] else "loading",
            "backend": "moss-soundeffect-v2.0",
            "repo": "OpenMOSS-Team/MOSS-SoundEffect-v2.0",
            "revision": _REVISION,
            "loaded": STATE["ready"],
            "busy": STATE["busy"],
            "pid": STATE["pid"],
            "started": STATE["started"],
            "load_seconds": STATE["load_seconds"],
            "generations": STATE["generations"],
            "device": "cuda",
            "dtype": "bfloat16",
            "sample_rate": int(pipe.sample_rate) if pipe else None,
            "max_seconds_policy": 30,
            "torchdynamo_disable": os.environ.get("TORCHDYNAMO_DISABLE"),
            "single_threaded_generate": True,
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
            prompt_val = req.get("prompt")
            if prompt_val is None or not str(prompt_val).strip():
                self._json(400, {"error": "prompt is required"})
                return
            prompt = str(prompt_val).strip()
            if len(prompt) > PROMPT_LIMIT:
                self._json(400, {"error": f"prompt too long (max {PROMPT_LIMIT} chars)"})
                return
            seconds = float(req.get("seconds", 10.0))
            if not (1.0 <= seconds <= 30.0):
                self._json(400, {"error": "seconds must be 1..30"})
                return
            steps = int(req.get("steps", 100))
            if not (1 <= steps <= 200):
                self._json(400, {"error": "steps must be 1..200"})
                return
            cfg = float(req.get("cfg_scale", 4.0))
            if not (0.0 < cfg <= 20.0):
                self._json(400, {"error": "cfg_scale must be in (0..20]"})
                return
            seed_raw = req.get("seed", 0)
            seed = 0 if seed_raw is None else int(seed_raw)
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
            import soundfile as sf
            from moss_sfx_core import generate

            t0 = time.perf_counter()
            wav, stats = generate(
                STATE["pipe"],
                prompt,
                seconds=seconds,
                steps=steps,
                cfg_scale=cfg,
                seed=seed,
            )
            buf = io.BytesIO()
            sr = stats["sample_rate"]
            sf.write(buf, wav.squeeze(0).numpy(), sr, format="WAV", subtype="PCM_16")
            data = buf.getvalue()
            elapsed = time.perf_counter() - t0
            STATE["generations"] += 1
            print(
                f"GENERATE ok seconds={seconds} steps={steps} "
                f"wall={elapsed:.2f}s bytes={len(data)}",
                flush=True,
            )
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Generation-Seconds", f"{elapsed:.3f}")
            self.send_header("X-Audio-Seconds", f"{seconds:.3f}")
            self.send_header("X-Seed", str(seed))
            self.end_headers()
            self.wfile.write(data)
        except Exception as exc:
            print(f"GENERATE failed: {type(exc).__name__}: {exc}", flush=True)
            traceback.print_exc()
            try:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass
        finally:
            STATE["busy"] = False
            GEN_LOCK.release()


HOST = assert_loopback_host(
    os.environ.get("MOSS_SFX_HOST", "127.0.0.1"),
    env_name="MOSS_SFX_HOST",
)
PORT = int(os.environ.get("MOSS_SFX_PORT", "8765"))


def main():
    print(f"MOSS-SoundEffect-v2 server pid={os.getpid()} binding {HOST}:{PORT}", flush=True)
    try:
        load()
    except Exception as exc:
        traceback.print_exc()
        STATE["load_error"] = f"{type(exc).__name__}: {exc}"
        print("MOSS_SFX_SERVER_FAILED", flush=True)
        return 2
    server = HTTPServer((HOST, PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())