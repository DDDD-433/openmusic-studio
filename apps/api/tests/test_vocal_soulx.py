"""Offline and fake-upstream acceptance tests for SoulX-Singer core and service."""

from __future__ import annotations

import asyncio
import hashlib
import io
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from openmusic.backends.vocal import (
    VOCAL_CLONE_CONSENT_STATEMENT,
    VocalNote,
    VocalNoteOverride,
    VocalRequest,
)
from openmusic.backends.vocal_soulx import (
    DEFAULT_SOULX_URL,
    SOULX_MAX_REFERENCE_BYTES,
    SOULX_SAMPLE_RATE,
    SOULX_VOICE_ID,
    VOCAL_ARTICLE_50_DISCLOSURE,
    VOCAL_CLONE_REAL_CONSENT_STATEMENT,
    SoulxConsentError,
    SoulxError,
    SoulxOriginError,
    SoulxReferenceUnavailableError,
    SoulxServiceUnavailableError,
    SoulxValidationError,
    SoulxVocalBackend,
    _soulx_origin,
    apply_note_gain_envelope,
    assert_same_origin_headers,
    build_soulx_score_segments,
    soulx_url,
    validate_reference_audio,
    validate_reference_transcript,
    validate_soulx_consent,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SOULX_SERVICE_DIR = REPO_ROOT / "scripts" / "services" / "soulx"
if str(SOULX_SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SOULX_SERVICE_DIR))

import download_weights  # noqa: E402
import service_utils  # noqa: E402
import soulx_core  # noqa: E402
import soulx_vocal_server  # noqa: E402


def make_pcm16_wav(
    seconds: float = 2.0,
    *,
    rate: int = SOULX_SAMPLE_RATE,
    amplitude: int = 8000,
    freq_hz: float = 220.0,
) -> bytes:
    frames = max(1, int(round(seconds * rate)))
    samples = [
        int(round(amplitude * math.sin(2.0 * math.pi * freq_hz * idx / rate)))
        for idx in range(frames)
    ]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wf.writeframes(struct.pack(f"<{frames}h", *samples))
    return buf.getvalue()


def make_float32_wav(
    seconds: float = 1.0,
    *,
    rate: int = SOULX_SAMPLE_RATE,
    amplitude: float = 0.25,
) -> bytes:
    frames = max(1, int(round(seconds * rate)))
    payload = struct.pack(
        f"<{frames}f",
        *[amplitude * math.sin(2.0 * math.pi * 261.63 * idx / rate) for idx in range(frames)],
    )
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 3, 1, rate, rate * 4, 4, 32)
    body = fmt + b"data" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WAVE" + body


def wav_rms_slice(wav_bytes: bytes, start_s: float, end_s: float) -> float:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        rate = wf.getframerate()
        frames = wf.getnframes()
        raw = wf.readframes(frames)
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    s = max(0, int(round(start_s * rate)))
    e = min(len(samples), int(round(end_s * rate)))
    seg = samples[s:e]
    return (sum(v * v for v in seg) / max(1, len(seg))) ** 0.5


def write_reference_wav(root: Path, name: str = "dry_ref.wav", seconds: float = 2.5) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(make_pcm16_wav(seconds=seconds))
    return path


def valid_consent() -> dict[str, Any]:
    return {"confirmed": True, "statement": VOCAL_CLONE_REAL_CONSENT_STATEMENT}


def basic_request(ref_path: Path | None = None) -> VocalRequest:
    return VocalRequest(
        bpm=120,
        time_signature="4/4",
        notes=[
            VocalNote(start_s=0.0, duration_s=0.5, midi_pitch=60, lyric="hello"),
            VocalNote(start_s=0.5, duration_s=0.5, midi_pitch=64, lyric="world"),
        ],
        voice=SOULX_VOICE_ID,
        reference_asset_id="a_dry_ref" if ref_path else None,
        reference_audio_path=str(ref_path) if ref_path else None,
        seed=42,
    )


# ---------------------------------------------------------------------------
# Loopback URL & same-origin contract
# ---------------------------------------------------------------------------


def test_soulx_url_loopback_restrictions(monkeypatch):
    monkeypatch.delenv("OPENMUSIC_VOCAL_URL", raising=False)
    assert soulx_url() == DEFAULT_SOULX_URL
    assert _soulx_origin("http://127.0.0.1:8400") == "http://127.0.0.1:8400"
    assert _soulx_origin("http://localhost:8400/") == "http://localhost:8400"
    assert _soulx_origin("http://[::1]:8400") == "http://[::1]:8400"

    for bad in (
        "http://example.com:8400",
        "http://10.0.0.2:8400",
        "http://192.168.1.50:8400",
        "http://0.0.0.0:8400",
        "http://user:pass@127.0.0.1:8400",
        "http://127.0.0.1:8400/api",
        "http://127.0.0.1:8400?foo=1",
        "ftp://127.0.0.1:8400",
        "http://127.0.0.1:99999",
    ):
        with pytest.raises(ValueError):
            _soulx_origin(bad)


def test_same_origin_contract_blocks_cross_origin_and_dns_rebinding():
    assert_same_origin_headers(None, "127.0.0.1:8000")
    assert_same_origin_headers("http://127.0.0.1:8000", "127.0.0.1:8000")
    assert_same_origin_headers("http://localhost:5173", "localhost:5173")

    with pytest.raises(SoulxOriginError):
        assert_same_origin_headers("http://127.0.0.1:5173", "127.0.0.1:8000")
    with pytest.raises(SoulxOriginError):
        assert_same_origin_headers("https://127.0.0.1:8000", "127.0.0.1:8000", scheme="http")
    with pytest.raises(SoulxOriginError):
        assert_same_origin_headers("http://evil.example", "127.0.0.1:8000")
    with pytest.raises(SoulxOriginError):
        assert_same_origin_headers(None, "evil.example:8000")
    with pytest.raises(SoulxOriginError):
        assert_same_origin_headers("http://127.0.0.1:8000", None)


# ---------------------------------------------------------------------------
# Strict consent, missing reference -> unavailable, bounds
# ---------------------------------------------------------------------------


def test_strict_consent_rejects_missing_false_or_mock_statement():
    with pytest.raises(SoulxConsentError):
        validate_soulx_consent(None)
    with pytest.raises(SoulxConsentError):
        validate_soulx_consent(
            {"confirmed": False, "statement": VOCAL_CLONE_REAL_CONSENT_STATEMENT}
        )
    with pytest.raises(SoulxConsentError):
        validate_soulx_consent({"confirmed": True, "statement": VOCAL_CLONE_CONSENT_STATEMENT})
    with pytest.raises(SoulxConsentError):
        validate_soulx_consent({"confirmed": True, "statement": "different"})

    ok = validate_soulx_consent(valid_consent())
    assert ok.confirmed is True
    assert ok.statement == VOCAL_CLONE_REAL_CONSENT_STATEMENT
    assert ok.recorded_at is not None


def test_missing_reference_and_transcript_classify_as_unavailable(tmp_path):
    with pytest.raises(SoulxReferenceUnavailableError):
        validate_reference_audio(None, allowed_root=tmp_path)
    with pytest.raises(SoulxReferenceUnavailableError):
        validate_reference_audio(tmp_path / "missing.wav", allowed_root=tmp_path)

    empty = tmp_path / "empty.wav"
    empty.write_bytes(b"")
    with pytest.raises(SoulxReferenceUnavailableError):
        validate_reference_audio(empty, allowed_root=tmp_path)

    with pytest.raises(SoulxReferenceUnavailableError):
        validate_reference_transcript("")
    with pytest.raises(SoulxReferenceUnavailableError):
        validate_reference_transcript(None)

    def ok_health(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok", "voices": [], "busy": False})

    async def check() -> None:
        missing_ref_backend = SoulxVocalBackend(
            "http://127.0.0.1:8400",
            reference_audio_path=tmp_path / "not_here.wav",
            reference_transcript="hello world",
            consent=valid_consent(),
            allowed_root=tmp_path,
            transport=httpx.MockTransport(ok_health),
        )
        health = await missing_ref_backend.health()
        assert health.status == "unavailable"
        assert health.ready is False
        assert health.voices == []
        assert await missing_ref_backend.is_available() is False

        no_ref_backend = SoulxVocalBackend(
            "http://127.0.0.1:8400",
            transport=httpx.MockTransport(ok_health),
        )
        svc = await no_ref_backend.service_health()
        assert svc.status == "ok"
        assert svc.voices == []
        assert svc.requires_reference is True
        assert svc.requires_transcript is True
        assert (await no_ref_backend.health()).status == "unavailable"
        assert await no_ref_backend.is_available() is False

        ref = write_reference_wav(tmp_path)
        ready_backend = SoulxVocalBackend(
            "http://127.0.0.1:8400",
            reference_audio_path=ref,
            reference_transcript="hello world",
            consent=valid_consent(),
            allowed_root=tmp_path,
            transport=httpx.MockTransport(ok_health),
        )
        assert (await ready_backend.health()).status == "ok"
        assert await ready_backend.is_available() is True

    asyncio.run(check())


def test_reference_path_traversal_size_and_wav_bounds(tmp_path):
    outside = tmp_path.parent / "outside_ref.wav"
    outside.write_bytes(make_pcm16_wav(seconds=2.0))
    try:
        with pytest.raises(SoulxValidationError):
            validate_reference_audio(outside, allowed_root=tmp_path)
    finally:
        outside.unlink(missing_ok=True)

    traversal = tmp_path / "sub" / ".." / ".." / "escape.wav"
    with pytest.raises(SoulxValidationError):
        validate_reference_audio(traversal, allowed_root=tmp_path)

    bad_wav = tmp_path / "corrupt.wav"
    bad_wav.write_bytes(b"NOT_A_WAV" * 100)
    with pytest.raises(SoulxValidationError):
        validate_reference_audio(bad_wav, allowed_root=tmp_path)

    too_short = write_reference_wav(tmp_path, "short.wav", seconds=0.5)
    with pytest.raises(SoulxValidationError):
        validate_reference_audio(too_short, allowed_root=tmp_path)

    too_long = write_reference_wav(tmp_path, "long.wav", seconds=31.0)
    with pytest.raises(SoulxValidationError):
        validate_reference_audio(too_long, allowed_root=tmp_path)

    oversized = tmp_path / "huge.wav"
    oversized.write_bytes(b"0" * (SOULX_MAX_REFERENCE_BYTES + 1))
    with pytest.raises(SoulxValidationError):
        validate_reference_audio(oversized, allowed_root=tmp_path)

    with pytest.raises(SoulxValidationError):
        validate_reference_transcript("こんにちは")
    with pytest.raises(SoulxValidationError):
        validate_reference_transcript("a " * 1001)


# ---------------------------------------------------------------------------
# Score mapping & sample-domain gain post-processing
# ---------------------------------------------------------------------------


def test_score_mapper_rests_slurs_overrides_segmentation_and_honesty():
    req = VocalRequest(
        bpm=120,
        notes=[
            VocalNote(start_s=1.0, duration_s=0.5, midi_pitch=60, lyric="hello"),
            VocalNote(start_s=1.55, duration_s=0.45, midi_pitch=62, lyric="-"),
            VocalNote(start_s=2.5, duration_s=0.5, midi_pitch=64, lyric="world!"),
        ],
        voice=SOULX_VOICE_ID,
        vibrato=0.4,
        per_note=[
            VocalNoteOverride(index=0, pitch_shift=1.6, gain=1.5),
            VocalNoteOverride(index=1, pitch_shift=-2.0),
        ],
    )
    segments, info = build_soulx_score_segments(req, language="en")
    assert len(segments) == 1
    seg = segments[0]
    assert seg.language == "English"
    assert seg.texts == ["<SP>", "hello", "hello", "<SP>", "world", "<SP>"]
    assert seg.note_types == [1, 2, 3, 1, 2, 1]
    assert seg.note_pitches == [0, 62, 60, 0, 64, 0]
    assert seg.durations_s[0] == 1.0  # leading 1.0s preserved for 0.0s alignment
    assert seg.durations_s[1] == 0.55  # 0.05s micro-gap absorbed cleanly
    assert seg.durations_s[3] == 0.5  # >0.2s gap -> <SP>
    assert info["vibrato_ignored"] is True
    assert info["pitch_shifts_rounded"] == 1

    # Mock voice rejected explicitly
    with pytest.raises(SoulxValidationError):
        build_soulx_score_segments(
            VocalRequest(
                notes=[VocalNote(start_s=0.0, duration_s=0.5, midi_pitch=60)],
                voice="mock-alto",
            )
        )

    # Multi-segment splitting on long timelines (>28s)
    long_notes = [
        VocalNote(start_s=i * 1.0, duration_s=0.8, midi_pitch=60, lyric="la")
        for i in range(60)
    ]
    long_segs, long_info = build_soulx_score_segments(
        VocalRequest(notes=long_notes, voice=SOULX_VOICE_ID)
    )
    assert long_info["segments_count"] >= 3
    assert all(seg.time_ms[1] > seg.time_ms[0] for seg in long_segs)
    assert long_segs[0].time_ms[0] == 0


def test_gain_envelope_scales_note_rms_and_normalizes_float32():
    f32 = make_float32_wav(seconds=1.5, amplitude=0.2)
    req = VocalRequest(
        notes=[
            VocalNote(start_s=0.1, duration_s=0.5, midi_pitch=60, lyric="la"),
            VocalNote(start_s=0.8, duration_s=0.5, midi_pitch=64, lyric="loo"),
        ],
        voice=SOULX_VOICE_ID,
        gain=1.0,
        per_note=[
            VocalNoteOverride(index=0, gain=0.25),
            VocalNoteOverride(index=1, gain=1.8),
        ],
    )
    out = apply_note_gain_envelope(f32, req)
    rms_quiet = wav_rms_slice(out, 0.15, 0.55)
    rms_loud = wav_rms_slice(out, 0.85, 1.25)
    assert rms_loud > rms_quiet * 5.0


# ---------------------------------------------------------------------------
# SoulxVocalBackend fake-upstream / offline tests
# ---------------------------------------------------------------------------


def test_soulx_backend_synthesizes_honestly_with_fake_upstream(tmp_path):
    ref = write_reference_wav(tmp_path, "dry_ref.wav", seconds=2.5)
    out_wav = tmp_path / "projects" / "p1" / "vocal.wav"
    recorded_requests: list[httpx.Request] = []
    progress_events: list[tuple[int, str]] = []
    fake_output = make_pcm16_wav(seconds=1.2, amplitude=6000)

    def handler(request: httpx.Request) -> httpx.Response:
        recorded_requests.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "voices": [], "busy": False})
        if request.url.path == "/synthesize":
            body_text = request.content.decode("latin-1", errors="ignore")
            assert "reference_audio" in body_text
            assert '"control": "score"' in body_text
            assert '"auto_shift": false' in body_text
            assert "sing a clear line" in body_text
            return httpx.Response(
                200,
                content=fake_output,
                headers={"X-Audio-Seconds": "1.200"},
            )
        return httpx.Response(404)

    async def on_progress(pct: int, stage: str) -> None:
        progress_events.append((pct, stage))

    backend = SoulxVocalBackend(
        "http://127.0.0.1:8400",
        reference_audio_path=ref,
        reference_transcript="sing a clear line",
        reference_language="en",
        consent=valid_consent(),
        allowed_root=tmp_path,
        request_origin="http://127.0.0.1:8000",
        request_host="127.0.0.1:8000",
        transport=httpx.MockTransport(handler),
    )
    req = basic_request(ref)
    result = asyncio.run(backend.synthesize(req, str(out_wav), on_progress))

    assert out_wav.is_file()
    assert not out_wav.with_name(f"{out_wav.name}.part").exists()
    assert out_wav.read_bytes() == fake_output
    assert result.sample_rate == SOULX_SAMPLE_RATE
    assert result.channels == 1
    assert result.duration_s == 1.2
    assert result.metadata["mock_vocal"] is False
    assert result.metadata["mock"] is False
    assert result.metadata["cloned_voice"] is True
    assert result.metadata["training_provenance_disclosed"] is False
    assert result.metadata["article_50_disclosure"] == VOCAL_ARTICLE_50_DISCLOSURE
    assert result.metadata["consent_statement"] == VOCAL_CLONE_REAL_CONSENT_STATEMENT
    assert result.metadata["reference_transcript"] == "sing a clear line"
    # Honest progress: no fake intermediate diffusion ticks
    assert progress_events == [
        (0, "connecting"),
        (5, "synthesizing"),
        (95, "writing"),
        (100, "done"),
    ]


def test_soulx_backend_failures_cancel_and_no_silent_mock(tmp_path):
    ref = write_reference_wav(tmp_path, "dry_ref.wav", seconds=2.5)
    out_wav = tmp_path / "out.wav"

    async def noop_progress(_pct: int, _stage: str) -> None:
        return None

    def connect_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async def scenario() -> None:
        down = SoulxVocalBackend(
            "http://127.0.0.1:8400",
            reference_audio_path=ref,
            reference_transcript="test line",
            consent=valid_consent(),
            allowed_root=tmp_path,
            transport=httpx.MockTransport(connect_error),
        )
        assert (await down.service_health()).status == "unavailable"
        assert await down.is_available() is False
        with pytest.raises(SoulxServiceUnavailableError):
            await down.synthesize(basic_request(ref), str(out_wav), noop_progress)
        assert not out_wav.exists()
        assert not out_wav.with_name(f"{out_wav.name}.part").exists()

        # Cross-origin blocked before HTTP
        cross_origin = SoulxVocalBackend(
            "http://127.0.0.1:8400",
            reference_audio_path=ref,
            reference_transcript="test line",
            consent=valid_consent(),
            allowed_root=tmp_path,
            request_origin="http://127.0.0.1:5173",
            request_host="127.0.0.1:8000",
            transport=httpx.MockTransport(connect_error),
        )
        with pytest.raises(SoulxOriginError):
            await cross_origin.synthesize(basic_request(ref), str(out_wav), noop_progress)

        # Output path escape blocked
        with pytest.raises(SoulxValidationError):
            await down.synthesize(
                basic_request(ref), str(tmp_path.parent / "escape.wav"), noop_progress
            )

        # Invalid WAV payload rejected cleanly
        bad_audio = SoulxVocalBackend(
            "http://127.0.0.1:8400",
            reference_audio_path=ref,
            reference_transcript="test line",
            consent=valid_consent(),
            allowed_root=tmp_path,
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"garbage")),
        )
        with pytest.raises(SoulxError):
            await bad_audio.synthesize(basic_request(ref), str(out_wav), noop_progress)
        assert not out_wav.exists()

        # Upstream HTTP 500 surfaces SoulxError with detail and writes no fallback
        server_fail = SoulxVocalBackend(
            "http://127.0.0.1:8400",
            reference_audio_path=ref,
            reference_transcript="test line",
            consent=valid_consent(),
            allowed_root=tmp_path,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(500, json={"error": "CUDA out of memory"})
            ),
        )
        with pytest.raises(SoulxError, match="CUDA out of memory"):
            await server_fail.synthesize(basic_request(ref), str(out_wav), noop_progress)
        assert not out_wav.exists()

        # Cancellation cleans up cleanly
        cancelled = SoulxVocalBackend(
            "http://127.0.0.1:8400",
            reference_audio_path=ref,
            reference_transcript="test line",
            consent=valid_consent(),
            allowed_root=tmp_path,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(200, content=make_pcm16_wav(1.0))
            ),
        )
        await cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled.synthesize(basic_request(ref), str(out_wav), noop_progress)
        assert not out_wav.exists()

        # In-flight cancellation aborts waiting HTTP request cleanly without temp residue
        request_started = asyncio.Event()

        class SlowAsyncTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
                request_started.set()
                await asyncio.sleep(5.0)
                return httpx.Response(200, content=make_pcm16_wav(1.0))

        mid_flight = SoulxVocalBackend(
            "http://127.0.0.1:8400",
            reference_audio_path=ref,
            reference_transcript="test line",
            consent=valid_consent(),
            allowed_root=tmp_path,
            transport=SlowAsyncTransport(),
        )
        synth_task = asyncio.create_task(
            mid_flight.synthesize(basic_request(ref), str(out_wav), noop_progress)
        )
        await request_started.wait()
        await mid_flight.cancel()
        with pytest.raises(asyncio.CancelledError):
            await synth_task
        assert not out_wav.exists()
        assert not (out_wav.with_suffix(".wav.part")).exists()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# External service manifest, offline alignment, and loopback server tests
# ---------------------------------------------------------------------------


def test_service_manifest_pins_and_excludes_gpl_and_preprocess():
    manifest = service_utils.load_manifest(SOULX_SERVICE_DIR / "manifest.json")
    assert manifest["shipped_voices"] == []
    assert manifest["default_port"] == 8400
    assert len(manifest["code_revision"]) == 40
    assert len(manifest["revision"]) == 40
    all_pkgs = " ".join(
        manifest["pip_packages"] + manifest["no_deps_pip_packages"] + manifest["torch_pins"]
    ).casefold()
    for forbidden in (
        "distance",
        "parselmouth",
        "nemo_toolkit",
        "funasr",
        "webrtcvad",
        "pyworld",
        "gradio",
    ):
        assert forbidden not in all_pkgs
    for f in manifest["files"]:
        assert f["bytes"] > 0
        assert len(f["sha256"]) == 64


def test_service_utils_manifest_verification_and_download_guard(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENMUSIC_ALLOW_NETWORK_DOWNLOAD", raising=False)
    assert download_weights.main() == 2

    monkeypatch.setenv("HF_TOKEN", "should_be_removed")
    service_utils.pin_hf_runtime(tmp_path / "hf-home", offline=True)
    assert "HF_TOKEN" not in os.environ
    assert os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] == "1"
    assert os.environ["HF_HUB_OFFLINE"] == "1"

    with pytest.raises(ValueError):
        service_utils.assert_loopback_host("0.0.0.0")
    assert service_utils.assert_loopback_host("127.0.0.1") == "127.0.0.1"

    # Build a tiny fake manifest + verified runtime layout
    cfg_bytes = b"infer:\n  n_steps: 32\n"
    ckpt_bytes = b"fake-checkpoint"
    ps_bytes = b'["<PAD>", "<SP>", "en_HH", "en_EH1", "en_L", "en_OW0"]'
    runtime = tmp_path / "runtime"
    snap = (
        runtime
        / "hf-home"
        / "hub"
        / "models--Soul-AILab--SoulX-Singer"
        / "snapshots"
        / ("a" * 40)
    )
    snap.mkdir(parents=True)
    (snap / "config.yaml").write_bytes(cfg_bytes)
    (snap / "model.pt").write_bytes(ckpt_bytes)
    code = runtime / "SoulX-Singer" / "soulxsinger" / "utils" / "phoneme"
    code.mkdir(parents=True)
    (code / "phone_set.json").write_bytes(ps_bytes)
    (runtime / "nltk_data" / "corpora").mkdir(parents=True)
    (runtime / "nltk_data" / "corpora" / "cmudict.zip").write_bytes(b"pk")
    (runtime / "nltk_data" / "taggers").mkdir(parents=True)
    (runtime / "nltk_data" / "taggers" / "averaged_perceptron_tagger.zip").write_bytes(b"pk")

    fake_manifest = {
        "repo_id": "Soul-AILab/SoulX-Singer",
        "revision": "a" * 40,
        "code_revision": "b" * 40,
        "files": [
            {
                "path": "config.yaml",
                "bytes": len(cfg_bytes),
                "sha256": hashlib.sha256(cfg_bytes).hexdigest(),
            },
            {
                "path": "model.pt",
                "bytes": len(ckpt_bytes),
                "sha256": hashlib.sha256(ckpt_bytes).hexdigest(),
            },
        ],
        "code_files": [
            {
                "path": "soulxsinger/utils/phoneme/phone_set.json",
                "bytes": len(ps_bytes),
                "sha256": hashlib.sha256(ps_bytes).hexdigest(),
            }
        ],
    }
    ok, errors = service_utils.verify_manifest(runtime, fake_manifest)
    assert ok is True, errors

    # Tampering model.pt fails SHA-256 verification
    (snap / "model.pt").write_bytes(b"tampered-ckpt!!")
    ok2, errors2 = service_utils.verify_manifest(runtime, fake_manifest)
    assert ok2 is False
    assert any("sha256 mismatch" in err for err in errors2)


def test_soulx_core_transcript_alignment_and_phone_set_validation():
    phone_set = {
        "<PAD>",
        "<SP>",
        "en_HH",
        "en_EH1",
        "en_L",
        "en_OW0",
        "en_W",
        "en_ER1",
        "en_D",
        "zh_ni3",
        "zh_hao3",
    }

    assert soulx_core.tokenize_transcript("Hello, world!", "English") == ["Hello", "world"]
    assert soulx_core.tokenize_transcript("你好", "Mandarin") == ["你", "好"]
    assert soulx_core.validate_phone_token("en_HH-EH1-L-OW0", phone_set) == "en_HH-EH1-L-OW0"
    assert soulx_core.validate_phone_token("en_UNKNOWN", phone_set) == "<SP>"

    # 100 frames (2.0s @ 50Hz): 10 sil, 35 @ A4 (440Hz=69),
    # 15 sil, 30 @ C4 (261.63Hz=60), 10 sil
    f0 = [0.0] * 10 + [440.0] * 35 + [0.0] * 15 + [261.63] * 30 + [0.0] * 10
    rms = [0.0] * 10 + [0.2] * 35 + [0.0] * 15 + [0.2] * 30 + [0.0] * 10

    def fake_g2p(words: list[str], _lang: str) -> list[str]:
        mapping = {"Hello": "en_HH-EH1-L-OW0", "world": "en_W-ER1-L-D", "<SP>": "<SP>"}
        return [mapping.get(w, "<SP>") for w in words]

    meta = soulx_core.align_transcript_to_prompt_meta(
        f0,
        rms,
        "Hello, world!",
        "English",
        g2p_fn=fake_g2p,
        phone_set=phone_set,
    )
    assert meta["text"] == "<SP> Hello <SP> world <SP>"
    assert meta["phoneme"] == "<SP> en_HH-EH1-L-OW0 <SP> en_W-ER1-L-D <SP>"
    assert meta["note_pitch"] == "0 69 0 60 0"
    assert meta["note_type"] == "1 2 1 2 1"
    assert meta["time"] == [0, 2000]


def test_loopback_server_roundtrip_with_soulx_backend(tmp_path):
    ref = write_reference_wav(tmp_path, "dry_ref.wav", seconds=2.5)
    out_wav = tmp_path / "synthesized.wav"

    class FakeEngine:
        def synthesize(self, *, reference_wav_bytes: bytes, payload: dict[str, Any]):
            assert len(reference_wav_bytes) > 0
            assert payload["reference_transcript"] == "sing a phrase"
            wav = make_pcm16_wav(seconds=1.25, amplitude=5000)
            return wav, 1.25, {"seed": payload["seed"]}

    state: dict[str, Any] = {
        "ready": False,
        "busy": False,
        "load_error": None,
        "load_seconds": 0.1,
        "generations": 0,
        "pid": 1234,
        "started": 0.0,
        "device": "cpu",
        "fp16": False,
        "sdpa_patched": True,
        "engine": FakeEngine(),
    }
    lock = threading.Lock()
    handler_cls = soulx_vocal_server.make_handler(state=state, gen_lock=lock, server_port=8400)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base = f"http://127.0.0.1:{port}"
        backend = SoulxVocalBackend(
            base,
            reference_audio_path=ref,
            reference_transcript="sing a phrase",
            consent=valid_consent(),
            allowed_root=tmp_path,
        )

        # While loading -> 503 health -> SoulxHealth(status="loading")
        loading = asyncio.run(backend.service_health())
        assert loading.status == "loading"
        assert loading.voices == []

        # Cross-origin direct request to loopback server is rejected (403)
        evil_resp = httpx.post(
            f"{base}/synthesize",
            headers={"Origin": "http://evil.example"},
            timeout=5.0,
            trust_env=False,
        )
        assert evil_resp.status_code == 403

        # Ready -> backend synthesizes end-to-end over real loopback TCP
        state["ready"] = True
        assert asyncio.run(backend.is_available()) is True

        async def noop_progress(_pct: int, _stage: str) -> None:
            return None

        # Busy server returns 503 without falling back to mock
        lock.acquire()
        try:
            with pytest.raises(SoulxServiceUnavailableError):
                asyncio.run(
                    backend.synthesize(basic_request(ref), str(out_wav), noop_progress)
                )
        finally:
            lock.release()

        result = asyncio.run(backend.synthesize(basic_request(ref), str(out_wav), noop_progress))
        assert out_wav.is_file()
        assert abs(result.duration_s - 1.25) < 1e-4
        assert result.sample_rate == SOULX_SAMPLE_RATE
        assert state["generations"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_safe_rel_rejects_unsafe_paths(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    good = service_utils._safe_rel(root, "config.yaml")
    assert good == (root / "config.yaml").resolve()

    for bad in (
        "",
        "   ",
        "D:x",
        "D:/inside",
        "C:\\windows\\system32",
        "../escape",
        "..\\escape",
        "/etc/passwd",
        "\\share\\file",
    ):
        assert service_utils._safe_rel(root, bad) is None


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell not on PATH")
def test_powershell_scripts_parse_cleanly():
    for name in ("install.ps1", "start.ps1", "health.ps1"):
        script = SOULX_SERVICE_DIR / name
        text = script.read_text(encoding="utf-8-sig")
        assert text.lstrip().startswith("#Requires -Version 5.1"), (
            f"{name} missing #Requires -Version 5.1"
        )
        cmd = (
            "$errs = $null; "
            "[void][System.Management.Automation.Language.Parser]::ParseFile("
            f"'{script}', [ref]$null, [ref]$errs); "
            "if ($errs.Count -gt 0) { $errs | ForEach-Object { $_.Message }; exit 1 }"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{name}: {proc.stdout}\n{proc.stderr}"


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell not on PATH")
def test_install_ps1_fail_closed_before_git_uv(tmp_path):
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    counter = tmp_path / "uv_git_calls.txt"
    counter.write_text("", encoding="utf-8")
    counter_escaped = str(counter).replace("%", "%%")

    for name in ("git", "uv"):
        (shim_dir / f"{name}.cmd").write_text(
            f"@echo off\r\necho called>>\"{counter_escaped}\"\r\nexit 0\r\n",
            encoding="utf-8",
        )

    services_root = tmp_path / "O'Brien" / "dir[1]"
    install_script = SOULX_SERVICE_DIR / "install.ps1"
    env = os.environ.copy()
    env["OPENMUSIC_SERVICES_ROOT"] = str(services_root)
    env.pop("OPENMUSIC_ALLOW_NETWORK_DOWNLOAD", None)
    env["PATH"] = f"{shim_dir};{env.get('PATH', '')}"

    proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-File",
            str(install_script),
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode != 0
    assert "called" not in counter.read_text(encoding="utf-8"), (
        "git/uv must not run without network consent"
    )
    assert "OPENMUSIC_ALLOW_NETWORK_DOWNLOAD" in (proc.stdout + proc.stderr)


def test_health_ps1_ipv6_uri_brackets():
    text = (SOULX_SERVICE_DIR / "health.ps1").read_text(encoding="utf-8-sig")
    assert "[$loopbackHost]" in text, "health.ps1 must bracket raw IPv6 loopback hosts"
    assert 'http://${uriHost}:$Port/health' in text


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell not on PATH")
def test_health_ps1_ipv6_loopback_exit_code():
    from http.server import BaseHTTPRequestHandler

    class V6Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/health":
                self.send_error(404)
                return
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    try:
        server = V6Server(("::1", 0), Handler)
    except OSError:
        pytest.skip("IPv6 loopback unavailable")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    health_script = SOULX_SERVICE_DIR / "health.ps1"

    try:
        env = os.environ.copy()
        env["SOULX_HOST"] = "::1"
        env["SOULX_PORT"] = str(port)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-File", str(health_script)],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
        assert '"status":"ok"' in proc.stdout
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell not on PATH")
def test_health_ps1_exit_codes_on_loopback(tmp_path):
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/health":
                self.send_error(404)
                return
            code = int(os.environ.get("OM_TEST_HEALTH_CODE", "200"))
            body = b'{"status":"ok"}' if code == 200 else b'{"status":"loading"}'
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    health_script = SOULX_SERVICE_DIR / "health.ps1"

    try:
        for code, expected in ((200, 0), (503, 2)):
            os.environ["OM_TEST_HEALTH_CODE"] = str(code)
            env = os.environ.copy()
            env["SOULX_PORT"] = str(port)
            env["OM_TEST_HEALTH_CODE"] = str(code)
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-File", str(health_script)],
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )
            assert proc.returncode == expected, f"HTTP {code}: {proc.stdout}\n{proc.stderr}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
