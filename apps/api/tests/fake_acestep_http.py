"""Loopback-only fake ACE-Step service for the browser integration test."""

import array
import json
import struct
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

SAMPLE_RATE = 48000
CHANNELS = 2

jobs = {}


def wav_bytes(seconds=10.0, value=0.25):
    """IEEE-float stereo WAV, matching what the real ACE-Step 1.5 turbo server returns."""
    frames = int(SAMPLE_RATE * seconds)
    samples = array.array("f", [value]) * (frames * CHANNELS)
    if sys.byteorder != "little":
        samples.byteswap()
    payload = samples.tobytes()
    block_align = CHANNELS * 4
    fmt = struct.pack(
        "<HHIIHH", 3, CHANNELS, SAMPLE_RATE, SAMPLE_RATE * block_align, block_align, 32
    )
    fact = struct.pack("<I", frames)
    body = (
        b"fmt "
        + struct.pack("<I", len(fmt))
        + fmt
        + b"fact"
        + struct.pack("<I", len(fact))
        + fact
        + b"data"
        + struct.pack("<I", len(payload))
        + payload
    )
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WAVE" + body


class Handler(BaseHTTPRequestHandler):
    def send_json(self, data):
        body = json.dumps({"code": 200, "data": data, "error": None}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            self.send_json({"status": "ok"})
        elif path == "/v1/stats":
            self.send_json({"avg_job_seconds": 2})
        elif path == "/v1/audio":
            body = wav_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/release_task":
            job_id = str(len(jobs) + 1)
            jobs[job_id] = {"polls": 0, "seed": body.get("seed", 42)}
            self.send_json({"task_id": job_id})
        elif self.path == "/query_result":
            job = jobs[body["task_id_list"][0]]
            job["polls"] += 1
            if job["polls"] < 3:
                self.send_json([{"status": 0}])
            else:
                result = [{"file": "/v1/audio?path=fake.wav", "seed_value": str(job["seed"]),
                           "metas": {"bpm": 110}, "dit_model": "acestep-v15-turbo"}]
                self.send_json([{"status": 1, "result": json.dumps(result)}])
        else:
            self.send_error(404)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 18081), Handler).serve_forever()
