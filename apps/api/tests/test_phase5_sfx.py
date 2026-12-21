"""Phase 5 acceptance: SFX mock render, MOSS adapter, jobs, gating, exports, library."""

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
from openmusic.backends.sfx import MockSfxBackend, SfxRequest, variant_paths
from openmusic.backends.sfx_moss import (
    MOSS_SFX_INSTALL_HINT,
    MossSfxBackend,
)

RATE = 24000


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.setenv("OPENMUSIC_SFX_BACKEND", "mock")
    monkeypatch.delenv("OPENMUSIC_MOSS_URL", raising=False)
    monkeypatch.delenv("OPENMUSIC_FFMPEG_PATH", raising=False)

    async def unavailable():
        return False

    monkeypatch.setattr(main, "moss_sfx_available", unavailable)
    with TestClient(main.app) as client:
        yield client


def make_project(client, *, name="SFX Lab", settings=None):
    project = client.post("/api/projects", json={"name": name}).json()
    if settings is not None:
        response = client.patch(f"/api/projects/{project['id']}", json={"settings": settings})
        assert response.status_code == 200, response.text
    return project


def wait_sfx(client, job_id, statuses=("succeeded", "failed", "cancelled"), attempts=600):
    job = None
    for _ in range(attempts):
        job = client.get(f"/api/sfx/jobs/{job_id}").json()
        if job["status"] in statuses:
            return job
        time.sleep(0.01)
    pytest.fail(f"SFX job timed out: {job}")


def generate(client, project_id, *, prompt="rain on a tin roof", duration=1, seed=7, **extra):
    body = {
        "prompt": prompt,
        "duration_s": duration,
        "model_id": "moss-sfx-2.0",
        "seed": seed,
        "project_id": project_id,
    }
    body.update(extra)
    response = client.post("/api/sfx", json=body)
    assert response.status_code == 201, response.text
    job = wait_sfx(client, response.json()["job_id"])
    assert job["status"] == "succeeded", job
    return job


def wav_bytes(seconds=1.0, rate=48000, amplitude=2000):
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
    return channels, width, rate, frames / rate, max(abs(value) for value in samples), rms


class SlowSfxBackend:
    """Offline fake backend used to exercise progress, queueing, and cancel."""

    name = "mock"

    def __init__(self, output_path, *, block=False, rate=8000):
        self.output_path = Path(output_path)
        self.block = block
        self.rate = rate
        self.cancelled = asyncio.Event()
        self.started = asyncio.Event()
        self.calls = []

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
        paths = variant_paths(self.output_path, req.variants)
        variants_ = []
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(wav_bytes(seconds=0.25, rate=self.rate, amplitude=1200))
            variants_.append((str(path), 0.25))
        await on_progress(100, "done")
        from openmusic.backends.sfx import SfxResult, SfxResultVariant

        outputs = [
            SfxResultVariant(
                output_path=path,
                duration_s=duration,
                seed=(req.seed or 0) + index,
                metadata={"mock_sfx": True, "mock": True, "seed": (req.seed or 0) + index},
            )
            for index, (path, duration) in enumerate(variants_)
        ]
        first = outputs[0]
        return SfxResult(
            output_path=first.output_path,
            duration_s=first.duration_s,
            sample_rate=self.rate,
            channels=1,
            seed=first.seed,
            metadata=first.metadata,
            variants=outputs if len(outputs) > 1 else [],
        )


def install_sfx_factory(monkeypatch, factory):
    monkeypatch.setattr(main, "make_sfx_backend", factory)


# ---------------------------------------------------------------------------
# Mock render: valid WAV, honest metadata, duration, determinism
# ---------------------------------------------------------------------------


def test_mock_sfx_job_renders_valid_honest_wav(client, tmp_path):
    project = make_project(client)
    job = generate(client, project["id"], duration=2, seed=11)
    assert job["progress"] == 100 and job["stage"] == "done"
    assert job["backend"] == "mock"
    assert job["mock"] is True and job["mock_sfx"] is True
    assert job["asset_ids"] == [job["asset_id"]]

    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["kind"] == "sfx"
    assert asset["mime"] == "audio/wav"
    assert asset["song_id"] is None
    assert asset["project_id"] == project["id"]
    assert abs(asset["duration_s"] - 2.0) < 1e-6
    metadata = asset["metadata"]
    assert metadata["mock_sfx"] is True and metadata["mock"] is True
    assert metadata["backend"] == "mock"
    assert metadata["model"] == "moss-sfx-2.0"
    assert metadata["prompt"] == "rain on a tin roof"
    assert metadata["duration_s"] == 2.0
    assert metadata["seed"] == 11
    assert metadata["variants"] == 1
    assert Path(asset["path"]).is_relative_to(tmp_path)

    channels, width, rate, duration, peak, rms = wav_stats(asset["path"])
    assert (channels, width, rate) == (1, 2, RATE)
    assert abs(duration - 2.0) < 1e-6
    assert peak > 500 and rms > 20
    assert client.get(f"/api/assets/{job['asset_id']}/file").content == Path(
        asset["path"]
    ).read_bytes()


def test_mock_sfx_is_deterministic_and_seed_sensitive(client):
    project = make_project(client)
    first = generate(client, project["id"], prompt="mechanical keys", duration=1, seed=3)
    second = generate(client, project["id"], prompt="mechanical keys", duration=1, seed=3)
    first_bytes = Path(client.get(f"/api/assets/{first['asset_id']}").json()["path"]).read_bytes()
    second_bytes = Path(
        client.get(f"/api/assets/{second['asset_id']}").json()["path"]
    ).read_bytes()
    assert first_bytes == second_bytes

    other = generate(client, project["id"], prompt="mechanical keys", duration=1, seed=4)
    other_bytes = Path(client.get(f"/api/assets/{other['asset_id']}").json()["path"]).read_bytes()
    assert other_bytes != first_bytes

    implicit_a = generate(client, project["id"], prompt="wind", duration=1, seed=None)
    implicit_b = generate(client, project["id"], prompt="wind", duration=1, seed=None)
    implicit_a_bytes = Path(
        client.get(f"/api/assets/{implicit_a['asset_id']}").json()["path"]
    ).read_bytes()
    implicit_b_bytes = Path(
        client.get(f"/api/assets/{implicit_b['asset_id']}").json()["path"]
    ).read_bytes()
    assert implicit_a_bytes == implicit_b_bytes
    assert implicit_a["seed"] == implicit_b["seed"]


def test_mock_sfx_variants_are_distinct_and_counted(client):
    project = make_project(client)
    job = generate(client, project["id"], duration=1, seed=9, variants=2)
    assert len(job["asset_ids"]) == 2
    assets = [client.get(f"/api/assets/{asset_id}").json() for asset_id in job["asset_ids"]]
    assert [asset["metadata"]["variant"] for asset in assets] == [0, 1]
    assert [asset["metadata"]["variants"] for asset in assets] == [2, 2]
    assert assets[0]["metadata"]["seed"] != assets[1]["metadata"]["seed"]
    assert Path(assets[0]["path"]).read_bytes() != Path(assets[1]["path"]).read_bytes()


# ---------------------------------------------------------------------------
# Progress, cancellation, queueing
# ---------------------------------------------------------------------------


def test_mock_sfx_progress_cancel_and_single_slot(client, monkeypatch):
    project = make_project(client)
    instances = []

    def factory(selected, output_path):
        backend = SlowSfxBackend(output_path, block=not instances)
        instances.append(backend)
        return backend

    install_sfx_factory(monkeypatch, factory)
    body = {
        "prompt": "queue me",
        "duration_s": 1,
        "model_id": "moss-sfx-2.0",
        "seed": 1,
        "project_id": project["id"],
    }
    first = client.post("/api/sfx", json=body).json()["job_id"]
    for _ in range(400):
        state = client.get(f"/api/sfx/jobs/{first}").json()
        if state["status"] == "running" and instances[0].started.is_set():
            break
        time.sleep(0.005)
    assert state["status"] == "running"
    assert state["progress"] >= 0

    second = client.post("/api/sfx", json=body).json()["job_id"]
    queued = client.get(f"/api/sfx/jobs/{second}").json()
    assert queued["status"] == "queued"
    assert queued["progress"] == 0
    assert len(instances) == 2
    assert len(instances[0].calls) == 1
    assert instances[1].calls == []

    cancel = client.post(f"/api/sfx/jobs/{first}/cancel")
    assert cancel.status_code == 200
    assert cancel.json() == {"cancelling": True}
    cancelled = wait_sfx(client, first)
    assert cancelled["status"] == "cancelled"
    assert cancelled["asset_ids"] == []
    assert not Path(
        main.data_dir() / "projects" / project["id"] / "sfx" / first / "output.wav"
    ).exists()

    final = wait_sfx(client, second)
    assert final["status"] == "succeeded", final
    assert len(final["asset_ids"]) == 1
    assert client.post(f"/api/sfx/jobs/{second}/cancel").json() == {"cancelling": False}
    assert client.get("/api/sfx/jobs/missing").status_code == 404
    assert client.post("/api/sfx/jobs/missing/cancel").status_code == 404


# ---------------------------------------------------------------------------
# Validation and registry gating
# ---------------------------------------------------------------------------


def test_sfx_validation_and_registry_gating(client):
    project = make_project(client)
    base = {
        "prompt": "rain",
        "duration_s": 1,
        "model_id": "moss-sfx-2.0",
        "project_id": project["id"],
    }
    for duration in (0.5, 31):
        response = client.post("/api/sfx", json={**base, "duration_s": duration})
        assert response.status_code == 422, response.text
    assert client.post("/api/sfx", json={**base, "prompt": ""}).status_code == 422
    assert client.post("/api/sfx", json={**base, "variants": 0}).status_code == 422
    assert client.post("/api/sfx", json={**base, "variants": 5}).status_code == 422
    assert client.post("/api/sfx", json={**base, "model_id": "missing"}).status_code == 404
    assert client.post(
        "/api/sfx", json={**base, "model_id": "ace-step-1.5"}
    ).status_code == 422

    restricted = {**base, "model_id": "stable-audio-3-small-sfx"}
    blocked = client.post("/api/sfx", json=restricted)
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["error"]["message"] == (
        "Enable restricted models before selecting this model"
    )
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.SfxJob)).all() == []

    patch = client.patch(
        f"/api/projects/{project['id']}",
        json={"settings": {"enable_restricted_models": True}},
    )
    assert patch.status_code == 200
    allowed = client.post("/api/sfx", json=restricted)
    assert allowed.status_code == 201, allowed.text
    assert wait_sfx(client, allowed.json()["job_id"])["status"] == "succeeded"

    over_cap = client.patch(
        f"/api/projects/{project['id']}", json={"settings": {"annual_revenue": 1000000}}
    )
    assert over_cap.status_code == 200
    denied = client.post("/api/sfx", json=restricted)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["message"] == "Model license limit reached: revenue_cap_usd"


def test_sfx_models_are_registry_gated_and_honest(client, monkeypatch):
    response = client.get("/api/sfx/models")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["backend"] == "mock" and body["mock"] is True
    by_id = {item["id"]: item for item in body["items"]}
    assert set(by_id) == {"moss-sfx-2.0", "stable-audio-3-small-sfx"}

    moss = by_id["moss-sfx-2.0"]
    assert moss["tier"] == "A"
    assert moss["backend"] == "moss"
    assert moss["active_backend"] == "mock"
    assert moss["available"] is False
    assert moss["allowed"] is True
    assert moss["blocked_reason"] is None
    assert moss["generation_available"] is True
    assert moss["install_hint"] == MOSS_SFX_INSTALL_HINT
    assert moss["license"]["weights_license"] == "Apache-2.0"
    assert moss["license"]["commercial_ok"] is True

    stable = by_id["stable-audio-3-small-sfx"]
    assert stable["tier"] == "B"
    assert stable["available"] is False
    assert stable["allowed"] is False
    assert stable["blocked_reason"] == "Enable restricted models before selecting this model"
    assert stable["generation_available"] is False
    assert stable["license"]["revenue_cap_usd"] == 1000000

    async def ready():
        return True

    monkeypatch.setattr(main, "moss_sfx_available", ready)
    available = client.get("/api/sfx/models").json()
    moss = {item["id"]: item for item in available["items"]}["moss-sfx-2.0"]
    assert moss["available"] is True
    assert moss["install_hint"] is None

    project = make_project(client, name="Allowed", settings={"enable_restricted_models": True})
    gated = client.get("/api/sfx/models", params={"project_id": project["id"]}).json()
    stable = {item["id"]: item for item in gated["items"]}["stable-audio-3-small-sfx"]
    assert stable["allowed"] is True and stable["blocked_reason"] is None
    assert stable["generation_available"] is True
    assert client.get("/api/sfx/models", params={"project_id": "missing"}).status_code == 404


def test_sfx_without_project_uses_the_dedicated_library_project(client):
    response = client.post(
        "/api/sfx",
        json={
            "prompt": "door slam",
            "duration_s": 1,
            "model_id": "moss-sfx-2.0",
            "seed": 2,
        },
    )
    assert response.status_code == 201, response.text
    job = wait_sfx(client, response.json()["job_id"])
    assert job["project_id"] == main.SFX_LIBRARY_PROJECT_ID
    assert job["status"] == "succeeded"
    project = client.get(f"/api/projects/{job['project_id']}").json()
    assert project["name"] == main.SFX_LIBRARY_PROJECT_NAME
    library = client.get("/api/sfx").json()
    assert library["total"] == 1
    assert library["items"][0]["id"] == job["asset_id"]


# ---------------------------------------------------------------------------
# MOSS adapter (MockTransport, fully offline)
# ---------------------------------------------------------------------------


def test_moss_adapter_health_and_generate_mapping(tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(200, content=wav_bytes(seconds=1.0, rate=48000))

    async def scenario():
        backend = MossSfxBackend(
            tmp_path / "moss.wav",
            "http://127.0.0.1:8200",
            transport=httpx.MockTransport(handler),
        )
        assert await backend.is_available() is True

        async def progress(value, stage):
            return None

        result = await backend.generate(
            SfxRequest(prompt="glass shatter", duration_s=1, steps=40, cfg_scale=3.5),
            progress,
        )
        assert result.duration_s == 1.0
        assert result.sample_rate == 48000
        assert result.metadata["service"] == "moss-loopback"
        assert (tmp_path / "moss.wav").read_bytes() == wav_bytes(seconds=1.0, rate=48000)
        payload = json.loads(calls[-1].content)
        assert payload == {
            "prompt": "glass shatter",
            "seconds": 1.0,
            "steps": 40,
            "cfg_scale": 3.5,
        }

        await backend.generate(SfxRequest(prompt="thunder", duration_s=2), progress)
        payload = json.loads(calls[-1].content)
        assert payload == {"prompt": "thunder", "seconds": 2.0}

    asyncio.run(scenario())


def test_moss_adapter_reports_unreachable_and_invalid_audio(tmp_path):
    def connect_error(request):
        raise httpx.ConnectError("connection refused", request=request)

    def server_error(request):
        return httpx.Response(500, json={"error": "CUDA out of memory"})

    def invalid_wav(request):
        return httpx.Response(200, content=b"not a wav")

    async def progress(value, stage):
        return None

    async def scenario():
        down = MossSfxBackend(
            tmp_path / "down.wav",
            "http://127.0.0.1:8200",
            transport=httpx.MockTransport(connect_error),
        )
        assert await down.is_available() is False
        with pytest.raises(RuntimeError) as unreachable:
            await down.generate(SfxRequest(prompt="rain"), progress)
        assert "MOSS SFX service is unavailable" in str(unreachable.value)
        assert not (tmp_path / "down.wav").exists()

        failing = MossSfxBackend(
            tmp_path / "failing.wav",
            "http://127.0.0.1:8200",
            transport=httpx.MockTransport(server_error),
        )
        with pytest.raises(RuntimeError) as rejected:
            await failing.generate(SfxRequest(prompt="rain"), progress)
        assert "HTTP 500" in str(rejected.value)
        assert "CUDA out of memory" in str(rejected.value)
        assert not (tmp_path / "failing.wav").exists()

        broken = MossSfxBackend(
            tmp_path / "broken.wav",
            "http://127.0.0.1:8200",
            transport=httpx.MockTransport(invalid_wav),
        )
        with pytest.raises(RuntimeError) as invalid:
            await broken.generate(SfxRequest(prompt="rain"), progress)
        assert "invalid WAV audio" in str(invalid.value)
        assert not (tmp_path / "broken.wav").exists()

        cancelled = MossSfxBackend(
            tmp_path / "cancelled.wav",
            "http://127.0.0.1:8200",
            transport=httpx.MockTransport(handler_for(wav_bytes())),
        )
        await cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled.generate(SfxRequest(prompt="rain"), progress)

    asyncio.run(scenario())


def handler_for(content):
    def handler(request):
        return httpx.Response(200, content=content)

    return handler


def test_moss_adapter_health_state_shapes(tmp_path):
    async def check(payload, status=200):
        backend = MossSfxBackend(
            tmp_path / "h.wav",
            "http://localhost:8200",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(status, json=payload)
            ),
        )
        return await backend.is_available()

    assert asyncio.run(check({"status": "ok"})) is True
    assert asyncio.run(check({"code": 200, "data": {"status": "ok"}})) is True
    assert asyncio.run(check({"ok": True})) is True
    assert asyncio.run(check({"status": "loading"})) is False
    assert asyncio.run(check({"ok": False})) is False
    assert asyncio.run(check({"status": "ok"}, status=503)) is False


def test_moss_unavailable_accepts_explicit_mock_override(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_SFX_BACKEND", "moss")
    monkeypatch.setenv("OPENMUSIC_MOSS_URL", "http://127.0.0.1:8765")

    async def unavailable():
        return False

    monkeypatch.setattr(main, "moss_sfx_available", unavailable)
    response = client.post(
        "/api/sfx",
        json={
            "prompt": "glass shatter",
            "duration_s": 1,
            "model_id": "moss-sfx-2.0",
            "project_id": project["id"],
            "backend": "mock",
        },
    )
    assert response.status_code == 201, response.text
    job = wait_sfx(client, response.json()["job_id"])
    assert job["status"] == "succeeded", job
    assert job["backend"] == "mock"
    assert job["mock"] is True and job["mock_sfx"] is True
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["metadata"]["backend"] == "mock"
    assert asset["metadata"]["mock"] is True and asset["metadata"]["mock_sfx"] is True


def test_moss_unavailable_without_override_stays_409(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_SFX_BACKEND", "moss")
    monkeypatch.setenv("OPENMUSIC_MOSS_URL", "http://127.0.0.1:8765")

    async def unavailable():
        return False

    monkeypatch.setattr(main, "moss_sfx_available", unavailable)
    blocked = client.post(
        "/api/sfx",
        json={
            "prompt": "glass shatter",
            "duration_s": 1,
            "model_id": "moss-sfx-2.0",
            "project_id": project["id"],
        },
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["message"] == MOSS_SFX_INSTALL_HINT


def test_sfx_backend_override_rejects_non_mock_values(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_SFX_BACKEND", "moss")
    response = client.post(
        "/api/sfx",
        json={
            "prompt": "glass shatter",
            "duration_s": 1,
            "model_id": "moss-sfx-2.0",
            "project_id": project["id"],
            "backend": "moss",
        },
    )
    assert response.status_code == 422, response.text


def test_moss_backend_selection_is_never_a_silent_mock(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_SFX_BACKEND", "moss")

    def down_factory(selected, output_path):
        def handler(request):
            raise httpx.ConnectError("connection refused", request=request)

        return MossSfxBackend(
            output_path,
            "http://127.0.0.1:8200",
            transport=httpx.MockTransport(handler),
        )

    install_sfx_factory(monkeypatch, down_factory)
    blocked = client.post(
        "/api/sfx",
        json={
            "prompt": "rain",
            "duration_s": 1,
            "model_id": "moss-sfx-2.0",
            "project_id": project["id"],
        },
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["message"] == MOSS_SFX_INSTALL_HINT
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.SfxJob)).all() == []
        assert session.exec(main.select(main.Asset)).all() == []

    audio = wav_bytes(seconds=1.0, rate=48000)

    def up_factory(selected, output_path):
        def handler(request):
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "ok"})
            return httpx.Response(200, content=audio)

        return MossSfxBackend(
            output_path,
            "http://127.0.0.1:8200",
            transport=httpx.MockTransport(handler),
        )

    install_sfx_factory(monkeypatch, up_factory)
    response = client.post(
        "/api/sfx",
        json={
            "prompt": "rain",
            "duration_s": 1,
            "model_id": "moss-sfx-2.0",
            "seed": 5,
            "project_id": project["id"],
        },
    )
    assert response.status_code == 201, response.text
    job = wait_sfx(client, response.json()["job_id"])
    assert job["status"] == "succeeded", job
    assert job["backend"] == "moss"
    assert job["mock"] is False and job["mock_sfx"] is False
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["metadata"]["mock_sfx"] is False
    assert asset["metadata"]["mock"] is False
    assert asset["metadata"]["backend"] == "moss"
    assert asset["metadata"]["requested_seed"] == 5
    assert asset["metadata"]["seed"] is None
    assert asset["duration_s"] == 1.0
    assert Path(asset["path"]).read_bytes() == audio


def test_moss_selection_rejects_unintegrated_sfx_model(client, monkeypatch):
    project = make_project(client, settings={"enable_restricted_models": True})
    monkeypatch.setenv("OPENMUSIC_SFX_BACKEND", "moss")
    response = client.post(
        "/api/sfx",
        json={
            "prompt": "rain",
            "duration_s": 1,
            "model_id": "stable-audio-3-small-sfx",
            "project_id": project["id"],
        },
    )
    assert response.status_code == 409, response.text
    assert "no MOSS backend integration" in response.json()["error"]["message"]


def test_moss_generate_failure_never_falls_back_to_mock(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setenv("OPENMUSIC_SFX_BACKEND", "moss")

    def factory(selected, output_path):
        def handler(request):
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "ok"})
            return httpx.Response(500, json={"error": "CUDA out of memory"})

        return MossSfxBackend(
            output_path,
            "http://127.0.0.1:8200",
            transport=httpx.MockTransport(handler),
        )

    install_sfx_factory(monkeypatch, factory)
    response = client.post(
        "/api/sfx",
        json={
            "prompt": "rain",
            "duration_s": 1,
            "model_id": "moss-sfx-2.0",
            "project_id": project["id"],
        },
    )
    assert response.status_code == 201, response.text
    job = wait_sfx(client, response.json()["job_id"])
    assert job["status"] == "failed"
    assert job["backend"] == "moss" and job["mock"] is False
    assert job["asset_ids"] == []
    assert "HTTP 500" in job["error"] and "CUDA out of memory" in job["error"]
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.Asset)).all() == []
    models = client.get("/api/sfx/models").json()
    moss = {item["id"]: item for item in models["items"]}["moss-sfx-2.0"]
    assert models["backend"] == "moss" and models["mock"] is False
    assert moss["active_backend"] == "moss"
    assert moss["available"] is False
    assert moss["generation_available"] is False
    assert moss["install_hint"] == MOSS_SFX_INSTALL_HINT


# ---------------------------------------------------------------------------
# Exports and library
# ---------------------------------------------------------------------------


def test_sfx_export_sidecar_notice_and_bytes(client):
    project = make_project(client)
    job = generate(client, project["id"], prompt="crisp mechanical keyboard", duration=1)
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
    assert exported["duration_s"] == 1.0

    provenance = json.loads(
        Path(exported["path"]).with_suffix(".json").read_text(encoding="utf-8")
    )
    assert provenance["app"] == "OpenMusic Studio"
    assert provenance["model"] == "moss-sfx-2.0"
    assert provenance["backend"] == "mock"
    assert provenance["mock"] is True
    assert provenance["mock_sfx"] is True
    assert provenance["sfx"] == {
        "model": "moss-sfx-2.0",
        "prompt": "crisp mechanical keyboard",
        "duration": 1.0,
        "backend": "mock",
        "mock": True,
    }
    notice = Path(exported["path"]).with_name("NOTICE.txt").read_text(encoding="utf-8")
    assert "MOSS-SoundEffect 2.0 (moss-sfx-2.0)" in notice
    assert "Apache-2.0" in notice
    assert "https://huggingface.co/OpenMOSS-Team/MOSS-SoundEffect-v2.0" in notice
    assert "deterministic mock preview" in notice
    assert "ACE-Step" not in notice


def test_sfx_export_mp3_uses_ffmpeg_and_missing_ffmpeg_blocks(client, tmp_path, monkeypatch):
    project = make_project(client)
    job = generate(client, project["id"], duration=1)
    monkeypatch.setenv("OPENMUSIC_FFMPEG_PATH", str(tmp_path / "missing-ffmpeg"))
    missing = client.post(
        "/api/exports", json={"asset_id": job["asset_id"], "format": "mp3"}
    )
    assert missing.status_code == 409, missing.text
    assert missing.json()["error"]["message"] == main.FFMPEG_MISSING_MESSAGE

    install_ffmpeg_shim(tmp_path, monkeypatch)
    mp3 = client.post("/api/exports", json={"asset_id": job["asset_id"], "format": "mp3"})
    assert mp3.status_code == 200, mp3.text
    exported = client.get(f"/api/assets/{mp3.json()['export_id']}").json()
    assert exported["mime"] == "audio/mpeg"
    assert Path(exported["path"]).read_bytes().startswith(b"SHIM:")


def test_sfx_library_filters_delete_and_file_download(client, tmp_path):
    project = make_project(client, name="Library A")
    other = make_project(client, name="Library B")
    rain = generate(client, project["id"], prompt="rain on glass", duration=1)
    keys = generate(client, project["id"], prompt="mechanical keyboard", duration=1)
    generate(client, other["id"], prompt="rain far away", duration=1)

    listing = client.get("/api/sfx", params={"project_id": project["id"]}).json()
    assert listing["total"] == 2
    assert {item["id"] for item in listing["items"]} == {rain["asset_id"], keys["asset_id"]}
    assert client.get("/api/sfx", params={"project_id": other["id"]}).json()["total"] == 1
    assert client.get("/api/sfx", params={"project_id": "missing"}).status_code == 404
    assert client.get("/api/sfx").json()["total"] == 3
    assert client.get("/api/sfx", params={"q": "rain"}).json()["total"] == 2
    assert client.get(
        "/api/sfx", params={"model": "stable-audio-3-small-sfx"}
    ).json()["total"] == 0
    assert client.get("/api/sfx", params={"since": "2999-01-01"}).json()["total"] == 0
    assert client.get("/api/sfx", params={"until": "2000-01-01"}).json()["total"] == 0

    path = Path(client.get(f"/api/assets/{rain['asset_id']}").json()["path"])
    assert client.get(f"/api/assets/{rain['asset_id']}/file").status_code == 200
    assert path.is_file()

    foreign = client.delete(
        f"/api/sfx/{rain['asset_id']}", headers={"Origin": "http://evil.example"}
    )
    assert foreign.status_code == 403
    assert path.is_file()

    deleted = client.delete(f"/api/sfx/{rain['asset_id']}")
    assert deleted.status_code == 200 and deleted.json() == {"deleted": True}
    assert not path.exists()
    assert client.get(f"/api/assets/{rain['asset_id']}").status_code == 404
    assert client.delete(f"/api/sfx/{rain['asset_id']}").status_code == 404

    seeded = seed_song(project["id"])
    assert client.delete(f"/api/sfx/{seeded['asset_id']}").status_code == 422


def test_sfx_mutations_enforce_same_origin(client):
    project = make_project(client)
    job = generate(client, project["id"], duration=1)
    foreign = {"Origin": "http://evil.example"}
    body = {
        "prompt": "rain",
        "duration_s": 1,
        "model_id": "moss-sfx-2.0",
        "project_id": project["id"],
    }
    assert client.post("/api/sfx", json=body, headers=foreign).status_code == 403
    assert client.post(
        f"/api/sfx/jobs/{job['job_id']}/cancel", headers=foreign
    ).status_code == 403
    assert client.delete(
        f"/api/sfx/{job['asset_id']}", headers=foreign
    ).status_code == 403


# ---------------------------------------------------------------------------
# Restart persistence
# ---------------------------------------------------------------------------


def test_sfx_jobs_and_assets_survive_restart_and_sweep(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_SFX_BACKEND", "mock")

    async def unavailable():
        return False

    monkeypatch.setattr(main, "moss_sfx_available", unavailable)
    with TestClient(main.app) as first:
        project = make_project(first)
        job = generate(first, project["id"], duration=1, seed=13)
        with main.Session(main.app.state.engine) as session:
            orphan = main.SfxJob(
                project_id=project["id"],
                model_id="moss-sfx-2.0",
                prompt="orphan",
                duration_s=1,
                variants=1,
                request_json=main.SfxRequest(prompt="orphan", duration_s=1).model_dump_json(),
            )
            session.add(orphan)
            session.commit()
            session.refresh(orphan)
            orphan_id = orphan.id
        part = (
            main.data_dir()
            / "projects"
            / project["id"]
            / "sfx"
            / job["job_id"]
            / "output.wav.part"
        )
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"partial")

    with TestClient(main.app) as second:
        restored = second.get(f"/api/sfx/jobs/{job['job_id']}").json()
        assert restored["status"] == "succeeded"
        assert restored["asset_ids"] == job["asset_ids"]
        asset = second.get(f"/api/assets/{job['asset_id']}").json()
        assert Path(asset["path"]).is_file()
        assert second.get("/api/sfx", params={"project_id": project["id"]}).json()[
            "total"
        ] == 1

        swept = second.get(f"/api/sfx/jobs/{orphan_id}").json()
        assert swept["status"] == "failed"
        assert swept["stage"] == "failed"
        assert swept["error"] == "Application stopped before SFX generation completed"
        assert not part.exists()


# ---------------------------------------------------------------------------
# Direct mock backend
# ---------------------------------------------------------------------------


def test_mock_backend_cancellation_discards_output(tmp_path):
    async def scenario():
        backend = MockSfxBackend(tmp_path / "cancel.wav")
        request = SfxRequest(prompt="cancel", duration_s=30, seed=1)

        async def progress(value, stage):
            if value >= 10:
                await backend.cancel()

        with pytest.raises(asyncio.CancelledError):
            await backend.generate(request, progress)
        assert not (tmp_path / "cancel.wav").exists()
        assert not (tmp_path / "cancel.wav.part").exists()

    asyncio.run(scenario())
