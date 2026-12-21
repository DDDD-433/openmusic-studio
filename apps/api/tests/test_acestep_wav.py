"""ACE-Step WAV downloads: IEEE-float input is normalized to browser-safe PCM16."""

import asyncio
import io
import json
import struct
import wave
from pathlib import Path

import httpx
import pytest

from openmusic.backends.acestep import AcestepBackend
from openmusic.backends.base import MusicRequest

SAMPLE_RATE = 48000
CHANNELS = 2
FRAMES = 12000  # 0.25 s


def float_wav_bytes(samples, *, sample_rate=SAMPLE_RATE, channels=CHANNELS):
    payload = struct.pack(f"<{len(samples)}f", *samples)
    block_align = channels * 4
    fmt = struct.pack(
        "<HHIIHH",
        3,
        channels,
        sample_rate,
        sample_rate * block_align,
        block_align,
        32,
    )
    fact = struct.pack("<I", len(samples) // channels)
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


def pcm16_wav_bytes(*, frames=FRAMES, sample_rate=SAMPLE_RATE, channels=CHANNELS):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as output:
        output.setparams((channels, 2, sample_rate, 0, "NONE", "not compressed"))
        output.writeframes(struct.pack("<h", 1000) * (frames * channels))
    return stream.getvalue()


def audio_handler(content):
    def handler(request):
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "task"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            entry = {
                "file": "/v1/audio?path=%2Ftmp%2Fa.wav",
                "seed_value": "7",
                "metas": {"bpm": 110},
                "dit_model": "acestep-v15-turbo",
            }
            return httpx.Response(
                200, json={"code": 200, "data": [{"status": 1, "result": json.dumps([entry])}]}
            )
        if request.url.path == "/v1/audio":
            return httpx.Response(200, content=content)
        raise AssertionError(request.url)

    return handler


async def generate(tmp_path, content):
    backend = AcestepBackend(
        tmp_path / "out.wav",
        "http://127.0.0.1:8001",
        transport=httpx.MockTransport(audio_handler(content)),
        poll_interval=0,
    )

    async def on_progress(value, stage):
        pass

    return await backend.generate(MusicRequest(prompt="test", duration_s=1), on_progress)


def test_ieee_float_wav_is_accepted_and_saved_as_pcm16(tmp_path):
    samples = [0.5, -0.5] * FRAMES
    samples[0] = 2.0
    samples[1] = -2.0
    samples[2] = float("nan")
    samples[3] = float("-inf")
    samples[4] = float("inf")

    result = asyncio.run(generate(tmp_path, float_wav_bytes(samples)))

    assert result.duration_s == pytest.approx(0.25)
    assert result.sample_rate == SAMPLE_RATE
    assert result.channels == CHANNELS
    assert result.seed == 7
    assert result.metadata == {
        "seed_value": "7",
        "metas": {"bpm": 110},
        "dit_model": "acestep-v15-turbo",
    }
    saved = Path(result.output_path)
    assert saved.is_file() and saved.stat().st_size > 44
    with wave.open(str(saved), "rb") as wav:
        assert wav.getnchannels() == CHANNELS
        assert wav.getframerate() == SAMPLE_RATE
        assert wav.getnframes() == FRAMES
        assert wav.getsampwidth() == 2
        assert wav.getcomptype() == "NONE"
        pcm = wav.readframes(3)
    assert pcm == struct.pack("<6h", 32767, -32768, 0, -32768, 32767, -16384)
    raw = saved.read_bytes()
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    assert struct.unpack_from("<H", raw, 20)[0] == 1
    assert struct.unpack_from("<H", raw, 34)[0] == 16


def test_pcm16_wav_is_saved_unchanged(tmp_path):
    content = pcm16_wav_bytes()

    result = asyncio.run(generate(tmp_path, content))

    assert result.duration_s == pytest.approx(0.25)
    assert result.sample_rate == SAMPLE_RATE
    assert result.channels == CHANNELS
    saved = Path(result.output_path)
    assert saved.read_bytes() == content
    with wave.open(str(saved), "rb") as wav:
        assert wav.getnframes() == FRAMES and wav.getsampwidth() == 2


def truncated_data(data, cut=64):
    shortened = data[:-cut]
    return shortened[:4] + struct.pack("<I", len(shortened) - 8) + shortened[8:]


def test_malformed_wav_is_rejected_without_leaving_a_file(tmp_path):
    valid = float_wav_bytes([0.0] * (FRAMES * CHANNELS))
    cases = {
        "empty": b"",
        "text": b"not a wav file",
        "header_only": valid[:40],
        "truncated_riff": valid[:-64],
        "data_past_end": truncated_data(valid),
        "zero_length_data": float_wav_bytes([]),
    }
    for name, content in cases.items():
        with pytest.raises(RuntimeError, match="ACE-Step returned invalid WAV audio"):
            asyncio.run(generate(tmp_path, content))
        assert not (tmp_path / "out.wav").exists(), name
