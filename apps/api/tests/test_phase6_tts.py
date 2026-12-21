"""Phase 6 acceptance: TTS mock render, Kokoro adapter, jobs, consent preview, exports."""

import asyncio
import io
import json
import struct
import time
import wave
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from phase3_helpers import install_ffmpeg_shim, seed_song

from openmusic import main
from openmusic.backends.tts import (
    MOCK_CLONE_PREVIEW_VOICE,
    MOCK_TTS_VOICES,
    SPEECH_ARTICLE_50_DISCLOSURE,
    MockTtsBackend,
    TtsRequest,
    TtsResult,
)
from openmusic.backends.tts_kokoro import (
    KOKORO_TTS_INSTALL_HINT,
    KOKORO_TTS_LOADING_HINT,
    KokoroTtsBackend,
    _kokoro_origin,
    kokoro_voice_items,
)

RATE = 24000


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "mock")
    monkeypatch.delenv("OPENMUSIC_KOKORO_URL", raising=False)
    monkeypatch.delenv("OPENMUSIC_FFMPEG_PATH", raising=False)
    with TestClient(main.app) as client:
        yield client


def make_project(client, *, name="Narration Lab", settings=None):
    project = client.post("/api/projects", json={"name": name}).json()
    if settings is not None:
        response = client.patch(f"/api/projects/{project['id']}", json={"settings": settings})
        assert response.status_code == 200, response.text
    return project


def wait_tts(client, job_id, statuses=("succeeded", "failed", "cancelled"), attempts=900):
    job = None
    for _ in range(attempts):
        job = client.get(f"/api/tts/jobs/{job_id}").json()
        if job["status"] in statuses:
            return job
        time.sleep(0.01)
    pytest.fail(f"TTS job timed out: {job}")


def generate(
    client,
    project_id=None,
    *,
    text="Welcome to the show.",
    voice="mock-narrator",
    speed=1.0,
    model_id="kokoro-82m",
    backend=None,
):
    body = {
        "text": text,
        "voice": voice,
        "speed": speed,
        "model_id": model_id,
    }
    if project_id is not None:
        body["project_id"] = project_id
    if backend is not None:
        body["backend"] = backend
    response = client.post("/api/tts", json=body)
    assert response.status_code == 201, response.text
    job = wait_tts(client, response.json()["job_id"])
    assert job["status"] == "succeeded", job
    return job


def wav_bytes(seconds=1.0, rate=RATE, amplitude=2000):
    stream = io.BytesIO()
    sample = struct.pack("<h", amplitude)
    with wave.open(stream, "wb") as output:
        output.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        output.writeframes(sample * int(rate * seconds))
    return stream.getvalue()


def wav_stats(path):
    with wave.open(str(path), "rb") as audio:
        channels = audio.getnchannels()
        width = audio.getsampwidth()
        rate = audio.getframerate()
        frames = audio.getnframes()
        raw = audio.readframes(frames)
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    rms = (sum(value * value for value in samples) / max(1, len(samples))) ** 0.5
    return (
        channels,
        width,
        rate,
        frames / rate,
        max(abs(value) for value in samples),
        rms,
    )


def consent():
    return {"confirmed": True, "statement": main.VOCAL_CLONE_CONSENT_STATEMENT}


def clone_body(asset_id, *, text="Reference-seeded preview.", backend=None):
    body = {
        "reference": {"asset_id": asset_id, "consent": consent()},
        "text": text,
    }
    if backend is not None:
        body["backend"] = backend
    return body


class SlowTtsBackend:
    """Offline fake backend used to exercise progress, queueing, and cancel."""

    name = "mock"

    def __init__(self, output_path, *, block=False, rate=RATE):
        self.output_path = Path(output_path)
        self.block = block
        self.rate = rate
        self.cancelled = asyncio.Event()
        self.started = asyncio.Event()
        self.calls = []

    async def health(self):
        return main.TtsHealth(status="ok", voices=[])

    async def is_available(self):
        return True

    async def cancel(self):
        self.cancelled.set()

    async def generate(self, req, on_progress):
        self.calls.append(req)
        self.started.set()
        await on_progress(10, "rendering")
        if self.block:
            while not self.cancelled.is_set():
                await asyncio.sleep(0.01)
            raise asyncio.CancelledError
        if self.cancelled.is_set():
            raise asyncio.CancelledError
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_path.write_bytes(wav_bytes(seconds=0.25, rate=self.rate, amplitude=1200))
        await on_progress(100, "done")
        return TtsResult(
            output_path=str(self.output_path),
            duration_s=0.25,
            sample_rate=self.rate,
            channels=1,
            metadata={
                "mock_speech": True,
                "mock": True,
                "voice": req.voice,
                "speed": req.speed,
            },
        )


def install_tts_factory(monkeypatch, factory):
    monkeypatch.setattr(main, "make_tts_backend", factory)


def kokoro_factory(handler, base_url="http://127.0.0.1:8300"):
    def factory(selected, output_path):
        return KokoroTtsBackend(
            output_path,
            base_url,
            transport=httpx.MockTransport(handler),
        )

    return factory


def health_ok_handler(audio, voices=None, *, header="1.0"):
    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "voices": voices if voices is not None else ["af_heart", "am_michael"],
                    "busy": False,
                },
            )
        return httpx.Response(
            200, content=audio, headers={"X-Audio-Seconds": header}
        )

    return handler


def connect_error_handler(request):
    raise httpx.ConnectError("connection refused", request=request)


# ---------------------------------------------------------------------------
# Mock render: valid WAV, honest metadata, determinism, speed
# ---------------------------------------------------------------------------


def test_mock_tts_render_is_valid_honest_and_downloadable(client, tmp_path):
    project = make_project(client)
    job = generate(client, project["id"], text="Welcome to the show.", speed=1.0)
    assert job["progress"] == 100 and job["stage"] == "done"
    assert job["backend"] == "mock"
    assert job["mock"] is True and job["mock_speech"] is True
    assert job["mock_clone_preview"] is False
    assert job["model"] == "kokoro-82m"
    assert job["voice"] == "mock-narrator"
    assert job["text"] == "Welcome to the show."
    assert job["speed"] == 1.0
    assert job["asset_ids"] == [job["asset_id"]]

    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["kind"] == "speech"
    assert asset["mime"] == "audio/wav"
    assert asset["song_id"] is None
    assert asset["project_id"] == project["id"]
    assert asset["duration_s"] > 0
    metadata = asset["metadata"]
    assert metadata["mock_speech"] is True
    assert metadata["mock"] is True
    assert metadata["backend"] == "mock"
    assert metadata["voice"] == "mock-narrator"
    assert metadata["text"] == "Welcome to the show."
    assert metadata["speed"] == 1.0
    assert metadata["model"] == "kokoro-82m"
    assert metadata["mock_clone_preview"] is False
    assert Path(asset["path"]).is_relative_to(tmp_path)

    channels, width, rate, duration, peak, rms = wav_stats(asset["path"])
    assert (channels, width, rate) == (1, 2, RATE)
    assert abs(duration - asset["duration_s"]) < 1e-6
    assert peak > 500 and rms > 100
    assert client.get(f"/api/assets/{job['asset_id']}/file").content == Path(
        asset["path"]
    ).read_bytes()


def test_mock_tts_is_deterministic_and_voice_speed_sensitive(client):
    project = make_project(client)
    first = generate(client, project["id"], text="Same words twice.", voice="mock-warm")
    second = generate(client, project["id"], text="Same words twice.", voice="mock-warm")
    first_bytes = Path(client.get(f"/api/assets/{first['asset_id']}").json()["path"]).read_bytes()
    second_bytes = Path(
        client.get(f"/api/assets/{second['asset_id']}").json()["path"]
    ).read_bytes()
    assert first_bytes == second_bytes

    other_voice = generate(
        client, project["id"], text="Same words twice.", voice="mock-bright"
    )
    other_bytes = Path(
        client.get(f"/api/assets/{other_voice['asset_id']}").json()["path"]
    ).read_bytes()
    assert other_bytes != first_bytes

    faster = generate(
        client,
        project["id"],
        text="Same words twice.",
        voice="mock-warm",
        speed=2.0,
    )
    faster_asset = client.get(f"/api/assets/{faster['asset_id']}").json()
    first_asset = client.get(f"/api/assets/{first['asset_id']}").json()
    assert faster_asset["duration_s"] < first_asset["duration_s"]
    assert Path(faster_asset["path"]).read_bytes() != first_bytes


def test_mock_tts_speed_is_modeled_honestly(client):
    project = make_project(client)
    normal = generate(client, project["id"], text="Speeding up the narration.", speed=1.0)
    slow = generate(client, project["id"], text="Speeding up the narration.", speed=0.5)
    fast = generate(client, project["id"], text="Speeding up the narration.", speed=2.0)
    normal_s = client.get(f"/api/assets/{normal['asset_id']}").json()["duration_s"]
    slow_s = client.get(f"/api/assets/{slow['asset_id']}").json()["duration_s"]
    fast_s = client.get(f"/api/assets/{fast['asset_id']}").json()["duration_s"]
    assert abs(slow_s - 2.0 * normal_s) < 0.02
    assert abs(fast_s - normal_s / 2.0) < 0.02
    assert slow["speed"] == 0.5 and fast["speed"] == 2.0


# ---------------------------------------------------------------------------
# Progress, cancellation, queueing
# ---------------------------------------------------------------------------


def test_mock_tts_progress_cancel_and_single_slot(client, monkeypatch):
    project = make_project(client)
    instances = []

    def factory(selected, output_path):
        backend = SlowTtsBackend(output_path, block=not instances)
        instances.append(backend)
        return backend

    install_tts_factory(monkeypatch, factory)
    body = {
        "text": "Queue me.",
        "voice": "mock-narrator",
        "model_id": "kokoro-82m",
        "project_id": project["id"],
    }
    first = client.post("/api/tts", json=body).json()["job_id"]
    state = {}
    for _ in range(400):
        state = client.get(f"/api/tts/jobs/{first}").json()
        if state["status"] == "running" and instances[0].started.is_set():
            break
        time.sleep(0.005)
    assert state["status"] == "running"
    assert state["progress"] >= 0

    second = client.post("/api/tts", json=body).json()["job_id"]
    queued = client.get(f"/api/tts/jobs/{second}").json()
    assert queued["status"] == "queued"
    assert queued["progress"] == 0
    assert len(instances) == 2
    assert len(instances[0].calls) == 1
    assert instances[1].calls == []

    cancel = client.post(f"/api/tts/jobs/{first}/cancel")
    assert cancel.status_code == 200
    assert cancel.json() == {"cancelling": True}
    cancelled = wait_tts(client, first)
    assert cancelled["status"] == "cancelled"
    assert cancelled["asset_ids"] == []
    assert not Path(
        main.data_dir() / "projects" / project["id"] / "tts" / first / "output.wav"
    ).exists()

    final = wait_tts(client, second)
    assert final["status"] == "succeeded", final
    assert len(final["asset_ids"]) == 1
    assert client.post(f"/api/tts/jobs/{second}/cancel").json() == {"cancelling": False}
    assert client.get("/api/tts/jobs/missing").status_code == 404
    assert client.post("/api/tts/jobs/missing/cancel").status_code == 404


# ---------------------------------------------------------------------------
# Voices and validation / gating
# ---------------------------------------------------------------------------


def test_mock_tts_voices_are_labeled_experimental(client):
    response = client.get("/api/tts/voices")
    assert response.status_code == 200
    body = response.json()
    assert body["backend"] == "mock" and body["mock"] is True
    assert body["available"] is True and body["status"] == "ok"
    assert body["total"] == len(MOCK_TTS_VOICES)
    assert {item["id"] for item in body["items"]} == {
        "mock-narrator",
        "mock-warm",
        "mock-bright",
        "mock-deep",
        MOCK_CLONE_PREVIEW_VOICE,
    }
    for item in body["items"]:
        assert item["kind"] == "preset"
        assert item["experimental"] is True
        assert item["available"] is True
        assert item["language"]
        assert item["name"]
        assert "mock" in item["description"].casefold()


def test_tts_validation_and_registry_lookup(client):
    project = make_project(client)
    base = {
        "text": "Hello there.",
        "voice": "mock-narrator",
        "model_id": "kokoro-82m",
        "project_id": project["id"],
    }
    assert client.post("/api/tts", json={**base, "text": ""}).status_code == 422
    assert client.post("/api/tts", json={**base, "text": "x" * 10001}).status_code == 422
    assert client.post("/api/tts", json={**base, "speed": 0.4}).status_code == 422
    assert client.post("/api/tts", json={**base, "speed": 2.1}).status_code == 422
    assert client.post("/api/tts", json={**base, "voice": "nope"}).status_code == 422
    assert client.post("/api/tts", json={**base, "model_id": "missing"}).status_code == 422
    assert (
        client.post("/api/tts", json={**base, "model_id": "ace-step-1.5"}).status_code
        == 422
    )
    assert client.post("/api/tts", json={**base, "backend": "kokoro"}).status_code == 422
    assert client.post("/api/tts", json={**base, "backend": "moss"}).status_code == 422
    assert (
        client.post("/api/tts", json={**base, "project_id": "missing"}).status_code
        == 404
    )
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.TtsJob)).all() == []
        assert session.exec(main.select(main.Asset)).all() == []


def test_unintegrated_tts_models_are_listed_honestly_and_409(client):
    project = make_project(client)
    models = {item["id"]: item for item in client.get("/api/models").json()["items"]}
    for model_id in ("qwen3-tts", "moss-tts", "chatterbox"):
        model = models[model_id]
        assert model["task"] == "tts"
        assert model["tier"] == "A"
        assert model["backend"] != "kokoro"
        assert "NOT INTEGRATED" in model["notes"]
        assert model["license"]["weights_license"] in {"Apache-2.0", "MIT"}
        # The placeholder snapshots are honestly flagged until full license text is archived.
        assert model["license_snapshot_incomplete"] is True
    assert models["chatterbox"]["watermark_required"] is True
    assert models["kokoro-82m"]["backend"] == "kokoro"
    assert models["kokoro-82m"]["license_snapshot_incomplete"] is True
    incomplete = client.post(
        "/api/models/kokoro-82m/accept-license",
        json={
            "license_hash": "sha256:" + "0" * 64,
            "project_id": project["id"],
            "confirmed": True,
        },
    )
    assert incomplete.status_code == 409

    for model_id in ("qwen3-tts", "moss-tts", "chatterbox"):
        for override in (None, "mock"):
            body = {
                "text": "Hello there.",
                "voice": "mock-narrator",
                "model_id": model_id,
                "project_id": project["id"],
            }
            if override is not None:
                body["backend"] = override
            response = client.post("/api/tts", json=body)
            assert response.status_code == 409, response.text
            assert "not integrated with any TTS backend" in (
                response.json()["error"]["message"]
            )
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.TtsJob)).all() == []
        assert session.exec(main.select(main.Asset)).all() == []


# ---------------------------------------------------------------------------
# Kokoro voices / health states
# ---------------------------------------------------------------------------


def test_kokoro_voices_states_and_install_hint(client, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "kokoro")
    install_tts_factory(monkeypatch, kokoro_factory(connect_error_handler))
    unavailable = client.get("/api/tts/voices").json()
    assert unavailable["backend"] == "kokoro"
    assert unavailable["mock"] is False
    assert unavailable["available"] is False
    assert unavailable["status"] == "unavailable"
    assert unavailable["items"] == [] and unavailable["total"] == 0
    assert unavailable["install_hint"] == KOKORO_TTS_INSTALL_HINT
    assert "unreachable" in unavailable["detail"]
    assert {item["id"] for item in unavailable["mock_voices"]} == {
        voice["id"] for voice in MOCK_TTS_VOICES
    }

    ok_handler = health_ok_handler(wav_bytes())
    install_tts_factory(monkeypatch, kokoro_factory(ok_handler))
    ready = client.get("/api/tts/voices").json()
    assert ready["available"] is True and ready["status"] == "ok"
    assert ready["total"] == 2
    assert ready["install_hint"] is None
    by_id = {item["id"]: item for item in ready["items"]}
    assert by_id["af_heart"]["kind"] == "preset"
    assert by_id["af_heart"]["experimental"] is False
    assert by_id["af_heart"]["available"] is True
    assert by_id["af_heart"]["language"] == "en-US"
    assert by_id["am_michael"]["language"] == "en-US"
    assert by_id["af_heart"]["name"] == "Heart"

    def loading_handler(request):
        return httpx.Response(
            200, json={"status": "loading", "voices": [], "busy": True}
        )

    install_tts_factory(monkeypatch, kokoro_factory(loading_handler))
    loading = client.get("/api/tts/voices").json()
    assert loading["available"] is False
    assert loading["status"] == "loading"
    assert loading["busy"] is True
    assert loading["install_hint"] == KOKORO_TTS_LOADING_HINT

    def error_handler(request):
        return httpx.Response(200, json={"status": "error", "error": "no CUDA device"})

    install_tts_factory(monkeypatch, kokoro_factory(error_handler))
    broken = client.get("/api/tts/voices").json()
    assert broken["available"] is False and broken["status"] == "error"
    assert broken["install_hint"] == KOKORO_TTS_INSTALL_HINT
    assert "no CUDA device" in broken["detail"]

    def http_loading(request):
        return httpx.Response(503, json={"status": "loading", "voices": [], "busy": True})

    install_tts_factory(monkeypatch, kokoro_factory(http_loading))
    http_loading_resp = client.get("/api/tts/voices").json()
    assert http_loading_resp["available"] is False and http_loading_resp["status"] == "loading"
    assert http_loading_resp["busy"] is True
    assert http_loading_resp["install_hint"] == KOKORO_TTS_LOADING_HINT

    def http_warming_error(request):
        return httpx.Response(503, json={"error": "warming up"})

    install_tts_factory(monkeypatch, kokoro_factory(http_warming_error))
    warming = client.get("/api/tts/voices").json()
    assert warming["available"] is False and warming["status"] == "loading"
    assert warming["install_hint"] == KOKORO_TTS_LOADING_HINT

    def http_error(request):
        return httpx.Response(503, json={"error": "no CUDA device"})

    install_tts_factory(monkeypatch, kokoro_factory(http_error))
    failing = client.get("/api/tts/voices").json()
    assert failing["available"] is False and failing["status"] == "error"
    assert "HTTP 503" in failing["detail"]


# ---------------------------------------------------------------------------
# Kokoro adapter (MockTransport, fully offline)
# ---------------------------------------------------------------------------


def test_kokoro_voice_items_accept_string_and_object_shapes():
    items = kokoro_voice_items(
        [
            "af_heart",
            "af_heart",
            {"id": "zf_xiaobei", "name": "Xiaobei", "language": "zh", "description": "CN voice"},
            {"id": "am_michael"},
            {"label": "No id"},
            42,
        ]
    )
    assert [item["id"] for item in items] == ["af_heart", "zf_xiaobei", "am_michael"]
    by_id = {item["id"]: item for item in items}
    assert by_id["af_heart"]["name"] == "Heart"
    assert by_id["af_heart"]["language"] == "en-US"
    assert by_id["zf_xiaobei"]["name"] == "Xiaobei"
    assert by_id["zf_xiaobei"]["language"] == "zh"
    assert by_id["zf_xiaobei"]["description"] == "CN voice"
    assert by_id["am_michael"]["language"] == "en-US"
    for item in items:
        assert item["kind"] == "preset"
        assert item["experimental"] is False
        assert item["available"] is True
    assert kokoro_voice_items("not a list") == []


def test_tts_backend_selection_defaults_and_validation(monkeypatch):
    monkeypatch.delenv("OPENMUSIC_TTS_BACKEND", raising=False)
    assert main.tts_backend_name() == "kokoro"
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "MOCK")
    assert main.tts_backend_name() == "mock"
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "qwen3")
    with pytest.raises(RuntimeError):
        main.tts_backend_name()
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "mock")
    backend = main.make_tts_backend("mock", Path("unused.wav"))
    assert backend.name == "mock"


def test_kokoro_adapter_health_shapes(tmp_path):
    async def check(payload, status=200):
        backend = KokoroTtsBackend(
            tmp_path / "h.wav",
            "http://localhost:8300",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(status, json=payload)
            ),
        )
        return await backend.health()

    ok = asyncio.run(check({"status": "ok", "voices": ["af_heart"], "busy": True}))
    assert ok.status == "ok" and ok.busy is True and ok.voices == ["af_heart"]
    assert asyncio.run(check({"status": "ready"})) .status == "ok"
    assert asyncio.run(check({"ok": True})).status == "ok"
    assert asyncio.run(check({"voices": ["af_heart"]})).status == "ok"
    assert asyncio.run(check({"status": "loading", "busy": True})).status == "loading"
    assert asyncio.run(check({"status": "starting"})).status == "loading"
    assert asyncio.run(check({"status": "error", "error": "boom"})).status == "error"
    assert asyncio.run(check({"ok": False})).status == "error"
    assert asyncio.run(check({"status": "ok"}, status=503)).status == "error"
    loading_503 = asyncio.run(
        check({"status": "loading", "voices": [], "busy": True}, status=503)
    )
    assert loading_503.status == "loading" and loading_503.busy is True
    assert asyncio.run(check({"error": "warming up"}, status=503)).status == "loading"


def test_kokoro_adapter_health_unreachable_and_invalid(tmp_path):
    async def scenario():
        down = KokoroTtsBackend(
            tmp_path / "down.wav",
            "http://127.0.0.1:8300",
            transport=httpx.MockTransport(connect_error_handler),
        )
        health = await down.health()
        assert health.status == "unavailable"
        assert "unreachable" in health.detail
        assert await down.is_available() is False

        broken = KokoroTtsBackend(
            tmp_path / "broken.wav",
            "http://127.0.0.1:8300",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=b"not json")
            ),
        )
        health = await broken.health()
        assert health.status == "error"
        assert "invalid JSON" in health.detail

    asyncio.run(scenario())


def test_kokoro_adapter_payload_wav_and_header_duration(tmp_path):
    calls = []
    audio = wav_bytes(seconds=1.0)
    header = {"value": "1.25"}

    def handler(request):
        calls.append(request)
        if request.url.path == "/generate":
            headers = {}
            if header["value"] is not None:
                headers["X-Audio-Seconds"] = header["value"]
            return httpx.Response(200, content=audio, headers=headers)
        return httpx.Response(200, json={"status": "ok", "voices": ["af_heart"]})

    async def progress(value, stage):
        return None

    async def scenario():
        backend = KokoroTtsBackend(
            tmp_path / "speech.wav",
            "http://127.0.0.1:8300",
            transport=httpx.MockTransport(handler),
        )
        result = await backend.generate(
            TtsRequest(text="Welcome to the show.", voice="af_heart", speed=1.25),
            progress,
        )
        payload = json.loads(calls[-1].content)
        assert payload == {
            "text": "Welcome to the show.",
            "voice": "af_heart",
            "speed": 1.25,
        }
        assert result.duration_s == 1.25
        assert result.sample_rate == RATE and result.channels == 1
        assert result.metadata["service"] == "kokoro-loopback"
        assert result.metadata["mock_speech"] is False
        assert result.metadata["duration_source"] == "x-audio-seconds"
        assert (tmp_path / "speech.wav").read_bytes() == audio
        assert not (tmp_path / "speech.wav.part").exists()

        header["value"] = None
        fallback = await backend.generate(
            TtsRequest(text="No header.", voice="af_heart", speed=1.0), progress
        )
        assert fallback.duration_s == 1.0
        assert fallback.metadata["duration_source"] == "wav-header"

    asyncio.run(scenario())


def test_kokoro_adapter_reports_unreachable_http_and_invalid_audio(tmp_path):
    def server_error(request):
        return httpx.Response(500, json={"error": "CUDA out of memory"})

    def invalid_wav(request):
        return httpx.Response(200, content=b"not a wav")

    async def progress(value, stage):
        return None

    async def scenario():
        down = KokoroTtsBackend(
            tmp_path / "down.wav",
            "http://127.0.0.1:8300",
            transport=httpx.MockTransport(connect_error_handler),
        )
        with pytest.raises(RuntimeError) as unreachable:
            await down.generate(TtsRequest(text="rain", voice="af_heart"), progress)
        assert "Kokoro TTS service is unavailable" in str(unreachable.value)
        assert not (tmp_path / "down.wav").exists()
        assert not (tmp_path / "down.wav.part").exists()

        failing = KokoroTtsBackend(
            tmp_path / "failing.wav",
            "http://127.0.0.1:8300",
            transport=httpx.MockTransport(server_error),
        )
        with pytest.raises(RuntimeError) as rejected:
            await failing.generate(TtsRequest(text="rain", voice="af_heart"), progress)
        assert "HTTP 500" in str(rejected.value)
        assert "CUDA out of memory" in str(rejected.value)
        assert not (tmp_path / "failing.wav").exists()

        broken = KokoroTtsBackend(
            tmp_path / "broken.wav",
            "http://127.0.0.1:8300",
            transport=httpx.MockTransport(invalid_wav),
        )
        with pytest.raises(RuntimeError) as invalid:
            await broken.generate(TtsRequest(text="rain", voice="af_heart"), progress)
        assert "invalid WAV audio" in str(invalid.value)
        assert not (tmp_path / "broken.wav").exists()

        cancelled = KokoroTtsBackend(
            tmp_path / "cancelled.wav",
            "http://127.0.0.1:8300",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=wav_bytes())),
        )
        await cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled.generate(TtsRequest(text="rain", voice="af_heart"), progress)
        assert not (tmp_path / "cancelled.wav").exists()

    asyncio.run(scenario())


def test_kokoro_url_is_restricted_to_loopback(tmp_path):
    assert _kokoro_origin("http://127.0.0.1:8300") == "http://127.0.0.1:8300"
    assert _kokoro_origin("http://localhost:8300/") == "http://localhost:8300"
    for value in (
        "http://example.com:8300",
        "http://10.0.0.2:8300",
        "http://user:pass@127.0.0.1:8300",
        "http://127.0.0.1:8300/path",
        "http://127.0.0.1:8300?q=1",
        "ftp://127.0.0.1:8300",
    ):
        with pytest.raises(ValueError):
            _kokoro_origin(value)
    with pytest.raises(ValueError):
        KokoroTtsBackend(tmp_path / "out.wav", "http://192.168.1.5:8300")


# ---------------------------------------------------------------------------
# Kokoro API path: honest 409, explicit mock override, real job
# ---------------------------------------------------------------------------


def test_kokoro_unavailable_is_409_with_hint_and_no_silent_mock(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "kokoro")
    install_tts_factory(monkeypatch, kokoro_factory(connect_error_handler))
    response = client.post(
        "/api/tts",
        json={
            "text": "Hello there.",
            "voice": "af_heart",
            "model_id": "kokoro-82m",
            "project_id": project["id"],
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["message"] == KOKORO_TTS_INSTALL_HINT
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.TtsJob)).all() == []
        assert session.exec(main.select(main.Asset)).all() == []


def test_kokoro_loading_blocks_with_loading_hint(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "kokoro")

    def loading_handler(request):
        return httpx.Response(200, json={"status": "loading", "voices": []})

    install_tts_factory(monkeypatch, kokoro_factory(loading_handler))
    response = client.post(
        "/api/tts",
        json={
            "text": "Hello there.",
            "voice": "af_heart",
            "project_id": project["id"],
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["message"] == KOKORO_TTS_LOADING_HINT


def test_kokoro_mock_override_is_explicit_and_honest(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "kokoro")

    def factory(selected, output_path):
        if selected == "mock":
            return MockTtsBackend(output_path)
        return KokoroTtsBackend(
            output_path,
            "http://127.0.0.1:8300",
            transport=httpx.MockTransport(connect_error_handler),
        )

    install_tts_factory(monkeypatch, factory)
    blocked = client.post(
        "/api/tts",
        json={
            "text": "No silent switch.",
            "voice": "af_heart",
            "project_id": project["id"],
        },
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["message"] == KOKORO_TTS_INSTALL_HINT

    job = generate(
        client,
        project["id"],
        text="Explicit preview.",
        backend="mock",
    )
    assert job["backend"] == "mock"
    assert job["mock"] is True and job["mock_speech"] is True
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["metadata"]["backend"] == "mock"
    assert asset["metadata"]["mock"] is True
    assert asset["metadata"]["mock_speech"] is True

    # A Kokoro voice id may be kept for an explicit preview; it stays mock-labeled.
    kept_voice = client.post(
        "/api/tts",
        json={
            "text": "Keep the selected voice id.",
            "voice": "af_heart",
            "project_id": project["id"],
            "backend": "mock",
        },
    )
    assert kept_voice.status_code == 201, kept_voice.text
    kept_job = wait_tts(client, kept_voice.json()["job_id"])
    assert kept_job["status"] == "succeeded", kept_job
    kept_asset = client.get(f"/api/assets/{kept_job['asset_id']}").json()
    assert kept_asset["metadata"]["voice"] == "af_heart"
    assert kept_asset["metadata"]["mock_speech"] is True
    assert kept_asset["metadata"]["backend"] == "mock"


def test_kokoro_job_renders_real_bytes_with_honest_labels(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "kokoro")
    audio = wav_bytes(seconds=1.0, amplitude=1200)
    install_tts_factory(monkeypatch, kokoro_factory(health_ok_handler(audio, header="1.0")))
    response = client.post(
        "/api/tts",
        json={
            "text": "Welcome to the show.",
            "voice": "af_heart",
            "model_id": "kokoro-82m",
            "project_id": project["id"],
            "speed": 1.0,
        },
    )
    assert response.status_code == 201, response.text
    job = wait_tts(client, response.json()["job_id"])
    assert job["status"] == "succeeded", job
    assert job["backend"] == "kokoro"
    assert job["mock"] is False and job["mock_speech"] is False
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["kind"] == "speech"
    assert asset["metadata"]["backend"] == "kokoro"
    assert asset["metadata"]["mock"] is False
    assert asset["metadata"]["mock_speech"] is False
    assert asset["metadata"]["voice"] == "af_heart"
    assert asset["metadata"]["model"] == "kokoro-82m"
    assert Path(asset["path"]).read_bytes() == audio
    assert abs(asset["duration_s"] - 1.0) < 1e-6

    unknown = client.post(
        "/api/tts",
        json={
            "text": "Unknown voice.",
            "voice": "xx_missing",
            "project_id": project["id"],
        },
    )
    assert unknown.status_code == 422, unknown.text
    assert "Unknown Kokoro TTS voice" in unknown.json()["error"]["message"]


def test_kokoro_generate_failure_never_falls_back_to_mock(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "kokoro")

    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "voices": ["af_heart"]})
        return httpx.Response(500, json={"error": "CUDA out of memory"})

    install_tts_factory(monkeypatch, kokoro_factory(handler))
    response = client.post(
        "/api/tts",
        json={
            "text": "This will fail.",
            "voice": "af_heart",
            "project_id": project["id"],
        },
    )
    assert response.status_code == 201, response.text
    job = wait_tts(client, response.json()["job_id"])
    assert job["status"] == "failed"
    assert job["backend"] == "kokoro" and job["mock"] is False
    assert job["asset_ids"] == []
    assert "HTTP 500" in job["error"] and "CUDA out of memory" in job["error"]
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.Asset)).all() == []


# ---------------------------------------------------------------------------
# Consent-gated clone preview
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", [None, "mock"])
def test_clone_preview_rejects_placeholder_statement(client, backend):
    project = make_project(client)
    seeded = seed_song(project["id"])
    body = {
        "reference": {
            "asset_id": seeded["asset_id"],
            "consent": {"confirmed": True, "statement": "."},
        },
        "text": "Preview this voice.",
    }
    if backend is not None:
        body["backend"] = backend
    response = client.post("/api/tts/clone-preview", json=body)
    assert response.status_code == 403, response.text
    assert "requires the exact consent statement" in response.json()["error"]["message"]
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.TtsJob)).all() == []


def test_clone_preview_requires_the_exact_consent_statement(client):
    project = make_project(client)
    seeded = seed_song(project["id"])
    bodies = [
        {"asset_id": seeded["asset_id"]},
        {
            "asset_id": seeded["asset_id"],
            "consent": {"confirmed": False, "statement": main.VOCAL_CLONE_CONSENT_STATEMENT},
        },
        {"asset_id": seeded["asset_id"], "consent": {"confirmed": True, "statement": "I agree"}},
        {
            "asset_id": seeded["asset_id"],
            "consent": {
                "confirmed": True,
                "statement": main.VOCAL_CLONE_CONSENT_STATEMENT + " ",
            },
        },
    ]
    for reference in bodies:
        response = client.post(
            "/api/tts/clone-preview",
            json={"reference": reference, "text": "Preview this voice."},
        )
        assert response.status_code == 403, response.text
        message = response.json()["error"]["message"]
        assert main.VOCAL_CLONE_CONSENT_STATEMENT in message
        assert "requires the exact consent statement" in message
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.TtsJob)).all() == []


def test_speech_asset_delete_removes_file_and_updates_job(client, tmp_path):
    project = make_project(client)
    job = generate(client, project["id"], text="Delete me.")
    asset_id = job["asset_id"]
    asset = client.get(f"/api/assets/{asset_id}").json()
    path = Path(asset["path"])
    assert path.is_file()
    assert client.get(f"/api/assets/{asset_id}/file").status_code == 200

    seeded = seed_song(project["id"])
    assert client.delete(f"/api/tts/{seeded['asset_id']}").status_code == 422

    deleted = client.delete(f"/api/tts/{asset_id}")
    assert deleted.status_code == 200 and deleted.json() == {"deleted": True}
    assert not path.exists()
    assert client.get(f"/api/assets/{asset_id}").status_code == 404
    assert client.delete(f"/api/tts/{asset_id}").status_code == 404

    stored = client.get(f"/api/tts/jobs/{job['job_id']}").json()
    assert asset_id not in stored["asset_ids"]
    assert stored["asset_id"] is None


def test_clone_preview_confirmed_without_backend_is_409_and_stores_consent(client):
    project = make_project(client)
    seeded = seed_song(project["id"])
    response = client.post(
        "/api/tts/clone-preview",
        json=clone_body(seeded["asset_id"]),
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["message"] == main.TTS_CLONE_UNAVAILABLE_MESSAGE
    with main.Session(main.app.state.engine) as session:
        jobs = session.exec(main.select(main.TtsJob)).all()
        assert len(jobs) == 1
        job = jobs[0]
        assert job.status == "failed"
        assert job.consent_statement == main.VOCAL_CLONE_CONSENT_STATEMENT
        assert job.consent_recorded_at is not None
        assert job.reference_asset_id == seeded["asset_id"]
        assert job.backend == "none"
        assert job.mock is False and job.mock_speech is False
        assert job.mock_clone_preview is False
        assert job.error == main.TTS_CLONE_UNAVAILABLE_MESSAGE
        assert job.output_json is None
        assert (
            session.exec(main.select(main.Asset).where(main.Asset.kind == "speech")).all()
            == []
        )


def test_clone_preview_mock_is_reference_seeded_and_never_a_real_clone(client, monkeypatch):
    project = make_project(client)
    first = seed_song(project["id"], title="Reference one")
    Path(first["path"]).write_bytes(wav_bytes(seconds=0.5, rate=8000, amplitude=1200))
    second = seed_song(project["id"], title="Reference two")
    Path(second["path"]).write_bytes(wav_bytes(seconds=0.6, rate=8000, amplitude=3000))
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "kokoro")

    def factory(selected, output_path):
        if selected == "mock":
            return MockTtsBackend(output_path)
        return KokoroTtsBackend(
            output_path,
            "http://127.0.0.1:8300",
            transport=httpx.MockTransport(connect_error_handler),
        )

    install_tts_factory(monkeypatch, factory)

    response = client.post(
        "/api/tts/clone-preview",
        json=clone_body(first["asset_id"], backend="mock"),
    )
    assert response.status_code == 201, response.text
    job = wait_tts(client, response.json()["job_id"])
    assert job["status"] == "succeeded", job
    assert job["backend"] == "mock"
    assert job["mock"] is True and job["mock_speech"] is True
    assert job["mock_clone_preview"] is True
    assert job["voice"] == MOCK_CLONE_PREVIEW_VOICE
    assert job["consent_recorded_at"] is not None

    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    metadata = asset["metadata"]
    assert asset["kind"] == "speech"
    assert metadata["mock_clone_preview"] is True
    assert metadata["experimental"] is True
    assert metadata["mock_speech"] is True
    assert metadata["mock"] is True
    assert metadata["backend"] == "mock"
    assert metadata["reference_asset_id"] == first["asset_id"]
    assert metadata.get("clone") is None
    assert wav_stats(asset["path"])[3] > 0

    same = client.post(
        "/api/tts/clone-preview",
        json=clone_body(first["asset_id"], backend="mock"),
    )
    same_job = wait_tts(client, same.json()["job_id"])
    same_asset = client.get(f"/api/assets/{same_job['asset_id']}").json()
    assert Path(same_asset["path"]).read_bytes() == Path(asset["path"]).read_bytes()

    other = client.post(
        "/api/tts/clone-preview",
        json=clone_body(second["asset_id"], backend="mock"),
    )
    other_job = wait_tts(client, other.json()["job_id"])
    other_asset = client.get(f"/api/assets/{other_job['asset_id']}").json()
    assert Path(other_asset["path"]).read_bytes() != Path(asset["path"]).read_bytes()


def test_clone_preview_reference_validation(client):
    project = make_project(client)
    seeded = seed_song(project["id"])
    missing = client.post(
        "/api/tts/clone-preview",
        json=clone_body("a_missing", backend="mock"),
    )
    assert missing.status_code == 404

    export_path = main.data_dir() / "seed" / "export-like.wav"
    export_path.parent.mkdir(parents=True, exist_ok=True)
    export_path.write_bytes(wav_bytes())
    with main.Session(main.app.state.engine) as session:
        export = main.Asset(
            project_id=project["id"],
            kind="export",
            path=str(export_path),
            mime="audio/wav",
            duration_s=1.0,
        )
        session.add(export)
        session.commit()
        session.refresh(export)
        export_id = export.id
    wrong_kind = client.post(
        "/api/tts/clone-preview",
        json=clone_body(export_id, backend="mock"),
    )
    assert wrong_kind.status_code == 422, wrong_kind.text
    assert "must be an audio" in wrong_kind.json()["error"]["message"]

    Path(seeded["path"]).unlink()
    missing_file = client.post(
        "/api/tts/clone-preview",
        json=clone_body(seeded["asset_id"], backend="mock"),
    )
    assert missing_file.status_code == 404


def test_clone_preview_validation_bounds_and_override_literal(client):
    project = make_project(client)
    seeded = seed_song(project["id"])
    empty = client.post(
        "/api/tts/clone-preview",
        json={**clone_body(seeded["asset_id"], backend="mock"), "text": ""},
    )
    assert empty.status_code == 422
    too_long = client.post(
        "/api/tts/clone-preview",
        json={**clone_body(seeded["asset_id"], backend="mock"), "text": "x" * 10001},
    )
    assert too_long.status_code == 422
    explicit_kokoro = client.post(
        "/api/tts/clone-preview",
        json=clone_body(seeded["asset_id"], backend="kokoro"),
    )
    assert explicit_kokoro.status_code == 422
    assert client.get("/api/tts/jobs/missing").status_code == 404
    assert client.post("/api/tts/jobs/missing/cancel").status_code == 404


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------


def test_speech_export_sidecar_notice_and_bytes(client):
    project = make_project(client)
    job = generate(client, project["id"], text="Export this narration.", speed=1.0)
    source = Path(client.get(f"/api/assets/{job['asset_id']}").json()["path"]).read_bytes()
    response = client.post(
        "/api/exports", json={"asset_id": job["asset_id"], "format": "wav"}
    )
    assert response.status_code == 200, response.text
    export_id = response.json()["export_id"]
    assert client.get(f"/api/exports/{export_id}/file").content == source

    exported = client.get(f"/api/assets/{export_id}").json()
    assert exported["kind"] == "export"
    assert exported["song_id"] is None
    assert exported["project_id"] == project["id"]
    assert exported["mime"] == "audio/wav"
    assert exported["duration_s"] == client.get(f"/api/assets/{job['asset_id']}").json()[
        "duration_s"
    ]

    text = "Export this narration."
    provenance = json.loads(
        Path(exported["path"]).with_suffix(".json").read_text(encoding="utf-8")
    )
    assert provenance["app"] == "OpenMusic Studio"
    assert provenance["model"] == "kokoro-82m"
    assert provenance["license"] == "Apache-2.0"
    assert provenance["voice"] == "mock-narrator"
    assert provenance["text"] == text
    assert provenance["speed"] == 1.0
    assert provenance["ai_generated"] is True
    assert provenance["backend"] == "mock"
    assert provenance["mock"] is True
    assert provenance["mock_speech"] is True
    assert provenance["mock_clone_preview"] is False
    assert provenance["speech"] == {
        "model": "kokoro-82m",
        "voice": "mock-narrator",
        "text": text,
        "backend": "mock",
        "mock": True,
    }
    notice = Path(exported["path"]).with_name("NOTICE.txt").read_text(encoding="utf-8")
    assert "Kokoro-82M (kokoro-82m)" in notice
    assert "Apache-2.0" in notice
    assert "https://huggingface.co/hexgrad/Kokoro-82M" in notice
    assert "EU AI Act Article 50 disclosure" in notice
    assert SPEECH_ARTICLE_50_DISCLOSURE in notice
    assert "deterministic mock preview" in notice
    assert "ACE-Step" not in notice


def test_speech_export_mp3_flac_shims_and_missing_ffmpeg(client, tmp_path, monkeypatch):
    project = make_project(client)
    job = generate(client, project["id"], text="Encode me.")
    monkeypatch.setenv("OPENMUSIC_FFMPEG_PATH", str(tmp_path / "missing-ffmpeg"))
    missing = client.post(
        "/api/exports", json={"asset_id": job["asset_id"], "format": "mp3"}
    )
    assert missing.status_code == 409, missing.text
    assert missing.json()["error"]["message"] == main.FFMPEG_MISSING_MESSAGE

    install_ffmpeg_shim(tmp_path, monkeypatch)
    for fmt, mime in (("mp3", "audio/mpeg"), ("flac", "audio/flac")):
        response = client.post(
            "/api/exports", json={"asset_id": job["asset_id"], "format": fmt}
        )
        assert response.status_code == 200, response.text
        exported = client.get(f"/api/assets/{response.json()['export_id']}").json()
        assert exported["mime"] == mime
        assert Path(exported["path"]).read_bytes().startswith(b"SHIM:")
        notice = Path(exported["path"]).with_name("NOTICE.txt").read_text(
            encoding="utf-8"
        )
        assert SPEECH_ARTICLE_50_DISCLOSURE in notice


def test_kokoro_export_is_labeled_real_and_gets_article_50(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "kokoro")
    audio = wav_bytes(seconds=1.0, amplitude=1200)
    install_tts_factory(monkeypatch, kokoro_factory(health_ok_handler(audio)))
    response = client.post(
        "/api/tts",
        json={
            "text": "Real local Kokoro speech.",
            "voice": "af_heart",
            "project_id": project["id"],
        },
    )
    assert response.status_code == 201, response.text
    job = wait_tts(client, response.json()["job_id"])
    exported_response = client.post(
        "/api/exports", json={"asset_id": job["asset_id"], "format": "wav"}
    )
    assert exported_response.status_code == 200, exported_response.text
    exported = client.get(f"/api/assets/{exported_response.json()['export_id']}").json()
    provenance = json.loads(
        Path(exported["path"]).with_suffix(".json").read_text(encoding="utf-8")
    )
    assert provenance["backend"] == "kokoro"
    assert provenance["mock"] is False
    assert provenance["mock_speech"] is False
    assert provenance["speech"]["backend"] == "kokoro"
    assert provenance["speech"]["mock"] is False
    notice = Path(exported["path"]).with_name("NOTICE.txt").read_text(encoding="utf-8")
    assert SPEECH_ARTICLE_50_DISCLOSURE in notice
    assert "deterministic mock preview" not in notice


def test_clone_preview_export_marks_preview_notice(client):
    project = make_project(client)
    seeded = seed_song(project["id"])
    response = client.post(
        "/api/tts/clone-preview",
        json=clone_body(seeded["asset_id"], backend="mock"),
    )
    job = wait_tts(client, response.json()["job_id"])
    exported_response = client.post(
        "/api/exports", json={"asset_id": job["asset_id"], "format": "wav"}
    )
    assert exported_response.status_code == 200, exported_response.text
    exported = client.get(f"/api/assets/{exported_response.json()['export_id']}").json()
    provenance = json.loads(
        Path(exported["path"]).with_suffix(".json").read_text(encoding="utf-8")
    )
    assert provenance["mock_clone_preview"] is True
    assert provenance["metadata"]["mock_clone_preview"] is True
    notice = Path(exported["path"]).with_name("NOTICE.txt").read_text(encoding="utf-8")
    assert "reference-seeded mock audio, not a real voice clone" in notice
    assert SPEECH_ARTICLE_50_DISCLOSURE in notice


# ---------------------------------------------------------------------------
# Same-origin, project scoping, restart persistence
# ---------------------------------------------------------------------------


def test_tts_mutations_enforce_same_origin(client):
    project = make_project(client)
    job = generate(client, project["id"])
    seeded = seed_song(project["id"])
    foreign = {"Origin": "http://evil.example"}
    body = {
        "text": "Hello.",
        "voice": "mock-narrator",
        "project_id": project["id"],
    }
    assert client.post("/api/tts", json=body, headers=foreign).status_code == 403
    assert client.post(
        "/api/tts/clone-preview",
        json=clone_body(seeded["asset_id"], backend="mock"),
        headers=foreign,
    ).status_code == 403
    assert client.post(
        f"/api/tts/jobs/{job['job_id']}/cancel", headers=foreign
    ).status_code == 403


def test_tts_without_project_uses_narration_library(client):
    response = client.post(
        "/api/tts",
        json={"text": "Library narration.", "voice": "mock-narrator"},
    )
    assert response.status_code == 201, response.text
    job = wait_tts(client, response.json()["job_id"])
    assert job["project_id"] == main.TTS_LIBRARY_PROJECT_ID
    assert job["status"] == "succeeded"
    project = client.get(f"/api/projects/{job['project_id']}").json()
    assert project["name"] == main.TTS_LIBRARY_PROJECT_NAME
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["project_id"] == main.TTS_LIBRARY_PROJECT_ID


def test_project_delete_removes_tts_jobs_assets_and_folder(client):
    project = make_project(client)
    job = generate(client, project["id"])
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    path = Path(asset["path"])
    assert path.is_file()
    deleted = client.delete(f"/api/projects/{project['id']}")
    assert deleted.status_code == 200 and deleted.json() == {"deleted": True}
    assert client.get(f"/api/projects/{project['id']}").status_code == 404
    assert client.get(f"/api/assets/{job['asset_id']}").status_code == 404
    assert client.get(f"/api/tts/jobs/{job['job_id']}").status_code == 404
    assert not path.exists()
    assert not (
        main.data_dir() / "projects" / project["id"] / "tts"
    ).exists()


def test_tts_jobs_and_assets_survive_restart_and_sweep(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_TTS_BACKEND", "mock")
    with TestClient(main.app) as first:
        project = make_project(first)
        job = generate(first, project["id"], text="Persist me.")
        with main.Session(main.app.state.engine) as session:
            orphan = main.TtsJob(
                project_id=project["id"],
                model_id="kokoro-82m",
                voice="mock-narrator",
                text="orphan",
                request_json=main.TtsRequest(
                    text="orphan", voice="mock-narrator"
                ).model_dump_json(),
            )
            session.add(orphan)
            session.commit()
            session.refresh(orphan)
            orphan_id = orphan.id
        part = (
            main.data_dir()
            / "projects"
            / project["id"]
            / "tts"
            / job["job_id"]
            / "output.wav.part"
        )
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"partial")

    with TestClient(main.app) as second:
        restored = second.get(f"/api/tts/jobs/{job['job_id']}").json()
        assert restored["status"] == "succeeded"
        assert restored["asset_ids"] == job["asset_ids"]
        asset = second.get(f"/api/assets/{job['asset_id']}").json()
        assert Path(asset["path"]).is_file()
        swept = second.get(f"/api/tts/jobs/{orphan_id}").json()
        assert swept["status"] == "failed"
        assert swept["stage"] == "failed"
        assert swept["error"] == "Application stopped before speech generation completed"
        assert not part.exists()


# ---------------------------------------------------------------------------
# Direct mock backend
# ---------------------------------------------------------------------------


def test_mock_backend_cancellation_discards_output(tmp_path):
    async def scenario():
        backend = MockTtsBackend(tmp_path / "cancel.wav")
        request = TtsRequest(
            text="A long narration that will be cancelled mid-render. " * 10,
            voice="mock-narrator",
            speed=0.5,
        )

        async def progress(value, stage):
            if value >= 10:
                await backend.cancel()

        with pytest.raises(asyncio.CancelledError):
            await backend.generate(request, progress)
        assert not (tmp_path / "cancel.wav").exists()
        assert not (tmp_path / "cancel.wav.part").exists()

    asyncio.run(scenario())
