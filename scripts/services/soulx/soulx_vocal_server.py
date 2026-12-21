"""Optional local-only HTTP loopback server for SoulX-Singer score synthesis.

Exposes GET /health and POST /synthesize (multipart/form-data with bounded
reference_audio WAV upload + JSON payload). Never serves shipped preset voices,
never triggers hidden downloads, and enforces loopback-only + same-origin bounds.
"""

from __future__ import annotations

import ipaddress
import json
import os
import sys
import threading
import time
import traceback
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from service_utils import (  # noqa: E402
    assert_loopback_host,
    hf_home,
    load_manifest,
    nltk_data_dir,
    pin_hf_runtime,
    repo_dir,
    resolve_snapshot_dir,
    service_root,
    verify_manifest,
)
from soulx_core import MAX_REFERENCE_BYTES, SAMPLE_RATE, SoulxRuntimeEngine  # noqa: E402

MAX_BODY_BYTES = MAX_REFERENCE_BYTES + 2 * 1024 * 1024
MAX_TRANSCRIPT_CHARS = 2000
MAX_SEGMENTS = 64

_GEN_LOCK = threading.Lock()
_MANIFEST = load_manifest(_HERE / "manifest.json")

STATE: dict[str, Any] = {
    "ready": False,
    "busy": False,
    "load_error": None,
    "load_seconds": None,
    "generations": 0,
    "pid": os.getpid(),
    "started": time.time(),
    "device": None,
    "fp16": False,
    "sdpa_patched": False,
    "engine": None,
}


def _is_loopback_name(host: str | None) -> bool:
    if not host:
        return False
    if host.strip().casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip()).is_loopback
    except ValueError:
        return False


def _split_host(host_header: str) -> tuple[str, int | None]:
    value = host_header.strip()
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return value, None
        name = value[1:end]
        rest = value[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return name, int(rest[1:])
        return name, None
    if value.count(":") == 1:
        name, _, port_text = value.partition(":")
        if port_text.isdigit():
            return name, int(port_text)
    return value, None


def validate_loopback_request(headers: Any, *, server_port: int) -> str | None:
    """Enforce loopback Host and block cross-origin browser requests."""
    host_header = headers.get("Host")
    if host_header:
        host_name, _ = _split_host(str(host_header))
        if not _is_loopback_name(host_name):
            return "Non-loopback Host header rejected"
    origin = headers.get("Origin")
    if not origin:
        return None
    parsed = urlsplit(str(origin))
    if parsed.scheme not in ("http", "https") or not _is_loopback_name(parsed.hostname):
        return "Cross-origin requests are not allowed"
    if host_header:
        host_name, host_port = _split_host(str(host_header))
        effective_host_port = host_port if host_port is not None else server_port
        default_origin_port = 443 if parsed.scheme == "https" else 80
        origin_port = parsed.port if parsed.port is not None else default_origin_port
        if (
            parsed.hostname.casefold() != host_name.casefold()
            or origin_port != effective_host_port
        ):
            return "Cross-origin requests are not allowed"
    return None


def parse_multipart_request(content_type: str, body: bytes) -> tuple[bytes, dict[str, Any]]:
    """Parse multipart/form-data containing reference_audio and JSON payload."""
    if not content_type or "multipart/form-data" not in content_type.casefold():
        raise ValueError("Expected multipart/form-data body")
    header_bytes = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
    message = BytesParser(policy=email_policy).parsebytes(header_bytes + body)
    if not message.is_multipart():
        raise ValueError("Malformed multipart/form-data request")

    reference_bytes: bytes | None = None
    payload_obj: dict[str, Any] | None = None
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        raw = part.get_payload(decode=True)
        if raw is None:
            continue
        if name == "reference_audio":
            reference_bytes = raw
        elif name == "payload":
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("payload must be a JSON object")
            payload_obj = parsed

    if reference_bytes is None or not reference_bytes:
        raise ValueError("reference_audio file is required")
    if len(reference_bytes) > MAX_REFERENCE_BYTES:
        raise ValueError(f"reference_audio exceeds {MAX_REFERENCE_BYTES} bytes")
    if payload_obj is None:
        raise ValueError("payload JSON field is required")
    transcript = str(payload_obj.get("reference_transcript", "")).strip()
    if not transcript:
        raise ValueError("reference_transcript is required")
    if len(transcript) > MAX_TRANSCRIPT_CHARS:
        raise ValueError(f"reference_transcript exceeds {MAX_TRANSCRIPT_CHARS} chars")
    segments = payload_obj.get("segments")
    if not isinstance(segments, list) or not segments or len(segments) > MAX_SEGMENTS:
        raise ValueError("segments must be a non-empty bounded list")
    return reference_bytes, payload_obj


def make_handler(
    *,
    state: dict[str, Any] | None = None,
    gen_lock: threading.Lock | None = None,
    server_port: int = 8400,
) -> type[BaseHTTPRequestHandler]:
    """Create a request handler bound to explicit state/lock (enables offline unit tests)."""
    active_state = state if state is not None else STATE
    active_lock = gen_lock if gen_lock is not None else _GEN_LOCK

    class SoulxRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _json(self, code: int, data: dict[str, Any]) -> None:
            body = json.dumps(data, ensure_ascii=True).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            origin_err = validate_loopback_request(self.headers, server_port=server_port)
            if origin_err is not None:
                self._json(403, {"error": origin_err})
                return
            if self.path != "/health":
                self._json(404, {"error": "not found"})
                return
            if active_state.get("load_error"):
                self._json(
                    503,
                    {
                        "status": "error",
                        "error": active_state["load_error"],
                        "loaded": False,
                        "voices": [],
                        "requires_reference": True,
                        "requires_transcript": True,
                    },
                )
                return
            payload = {
                "status": "ok" if active_state["ready"] else "loading",
                "backend": "soulx-singer",
                "repo": _MANIFEST["repo_id"],
                "revision": _MANIFEST["revision"],
                "code_revision": _MANIFEST["code_revision"],
                "loaded": bool(active_state["ready"]),
                "busy": bool(active_state["busy"]),
                "voices": [],
                "requires_reference": True,
                "requires_transcript": True,
                "supported_languages": list(_MANIFEST["supported_languages"]),
                "control_mode": "score",
                "sample_rate": SAMPLE_RATE,
                "device": active_state.get("device"),
                "fp16": bool(active_state.get("fp16")),
                "sdpa_patched": bool(active_state.get("sdpa_patched")),
                "pid": active_state.get("pid"),
                "started": active_state.get("started"),
                "load_seconds": active_state.get("load_seconds"),
                "generations": active_state.get("generations", 0),
                "single_threaded_generate": True,
                "offline": os.environ.get("HF_HUB_OFFLINE"),
            }
            self._json(200 if active_state["ready"] else 503, payload)

        def do_POST(self) -> None:  # noqa: N802
            origin_err = validate_loopback_request(self.headers, server_port=server_port)
            if origin_err is not None:
                self._json(403, {"error": origin_err})
                return
            if self.path != "/synthesize":
                self._json(404, {"error": "not found"})
                return

            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._json(400, {"error": "invalid Content-Length"})
                return
            if length <= 0 or length > MAX_BODY_BYTES:
                status_code = 413 if length > MAX_BODY_BYTES else 400
                self._json(status_code, {"error": "invalid body length"})
                return

            raw_body = self.rfile.read(length)
            try:
                ref_bytes, payload = parse_multipart_request(
                    self.headers.get("Content-Type", ""), raw_body
                )
            except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                self._json(400, {"error": f"bad request: {exc}"})
                return

            if not active_state["ready"] or active_state.get("engine") is None:
                self._json(503, {"error": "model still loading"})
                return
            if not active_lock.acquire(blocking=False):
                self._json(503, {"error": "busy"})
                return

            t0 = time.monotonic()
            try:
                active_state["busy"] = True
                wav_bytes, audio_seconds, meta = active_state["engine"].synthesize(
                    reference_wav_bytes=ref_bytes,
                    payload=payload,
                )
                elapsed = time.monotonic() - t0
                active_state["generations"] = int(active_state.get("generations", 0)) + 1
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav_bytes)))
                self.send_header("X-Audio-Seconds", f"{audio_seconds:.3f}")
                self.send_header("X-Generation-Seconds", f"{elapsed:.3f}")
                self.send_header("X-Sample-Rate", str(SAMPLE_RATE))
                self.send_header("X-Seed", str(meta.get("seed", payload.get("seed", 0))))
                self.send_header("X-Control-Mode", "score")
                self.send_header("X-Model-Id", "soulx-singer-1.0")
                self.end_headers()
                self.wfile.write(wav_bytes)
            except ValueError as exc:
                self._json(422, {"error": str(exc)})
            except Exception as exc:
                traceback.print_exc()
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            finally:
                active_state["busy"] = False
                active_lock.release()

    return SoulxRequestHandler


def load_engine() -> None:
    t0 = time.monotonic()
    root = service_root()
    pin_hf_runtime(hf_home(), offline=True)
    ok, errors = verify_manifest(root, _MANIFEST)
    if not ok:
        raise RuntimeError("Manifest verification failed: " + "; ".join(errors))
    snapshot = resolve_snapshot_dir(root, _MANIFEST)
    use_fp16 = os.environ.get("SOULX_FP16", "1").strip() != "0"
    engine = SoulxRuntimeEngine(
        code_root=repo_dir(),
        snapshot_dir=snapshot,
        nltk_dir=nltk_data_dir(),
        use_fp16=use_fp16,
    )
    STATE["engine"] = engine
    STATE["device"] = engine.device
    STATE["fp16"] = engine.use_fp16
    STATE["sdpa_patched"] = engine.sdpa_patched
    STATE["load_seconds"] = round(time.monotonic() - t0, 3)
    STATE["ready"] = True


def _load_worker() -> None:
    try:
        load_engine()
    except Exception as exc:
        traceback.print_exc()
        STATE["load_error"] = f"{type(exc).__name__}: {exc}"
        print("SOULX_VOCAL_SERVER_FAILED", flush=True)


def main() -> int:
    host = assert_loopback_host(
        os.environ.get("SOULX_HOST", "127.0.0.1"),
        env_name="SOULX_HOST",
    )
    port = int(os.environ.get("SOULX_PORT", str(_MANIFEST["default_port"])))
    if not 1 <= port <= 65535:
        raise ValueError(f"Invalid SOULX_PORT: {port}")

    print(f"SoulX-Singer vocal server pid={os.getpid()} binding {host}:{port}", flush=True)
    server = ThreadingHTTPServer((host, port), make_handler(server_port=port))
    threading.Thread(target=_load_worker, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0 if STATE["ready"] and not STATE.get("load_error") else 2


if __name__ == "__main__":
    raise SystemExit(main())
