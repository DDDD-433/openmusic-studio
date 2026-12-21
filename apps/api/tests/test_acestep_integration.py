"""End-to-end API integration with an in-memory ACE-Step server."""

import hashlib
import json
import struct
import time
import wave
from io import BytesIO

import httpx
import license_helpers
import pytest
from fake_acestep_http import wav_bytes as float_wav_bytes
from fastapi.testclient import TestClient

from openmusic import main
from openmusic.backends.acestep import AcestepBackend

XL_MODEL_ID = "ace-step-1.5-xl"
SYNTHETIC_XL_SNAPSHOT = (
    b"Synthetic test-only license snapshot for ace-step-1.5-xl.\n"
    b"Not a real license; used only by test_acestep_integration.py.\n"
)


@pytest.fixture
def synthetic_xl_license(tmp_path, monkeypatch):
    """Isolated verified-looking fixture snapshot; never real XL licensing verification."""
    models_root = tmp_path / "synthetic-models"
    licenses_dir = models_root / "licenses"
    licenses_dir.mkdir(parents=True)
    snapshot = licenses_dir / "ace-step-1.5-xl-MIT.txt"
    snapshot.write_bytes(SYNTHETIC_XL_SNAPSHOT)

    real_xl = next(model for model in main.registry() if model["id"] == XL_MODEL_ID)
    monkeypatch.setattr(main, "models_dir", lambda: models_root)
    monkeypatch.setattr(main, "registry", lambda: [dict(real_xl)])
    main._license_manifest_cache = None
    main._music_backend_override = None
    try:
        canonical = snapshot.read_bytes().replace(b"\r\n", b"\n")
        digest = "sha256:" + hashlib.sha256(canonical).hexdigest()
        manifest = {
            "schema_version": 1,
            "updated_at": "2026-11-21",
            "snapshots": [
                {
                    "model_id": XL_MODEL_ID,
                    "file": snapshot.name,
                    "snapshot_sha256": digest,
                    "verified_complete": True,
                    "notes": "Synthetic test-only fixture; not a real verified XL license.",
                }
            ],
        }
        (licenses_dir / "licenses.json").write_text(json.dumps(manifest), encoding="utf-8")
        yield
    finally:
        main._license_manifest_cache = None
        main._music_backend_override = None


def wav_bytes():
    stream = BytesIO()
    with wave.open(stream, "wb") as output:
        output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        output.writeframes(b"\0\0" * 8000)
    return stream.getvalue()


def wait_for(client, job_id, statuses):
    for _ in range(200):
        job = client.get(f"/api/generations/{job_id}").json()
        if job["status"] in statuses:
            return job
        time.sleep(0.02)
    raise AssertionError("Generation did not reach the expected state")


def test_real_mode_fake_server_generate_versions_and_export(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    submitted = []

    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(200, json={"code": 200, "data": {"avg_job_seconds": 10}})
        if request.url.path == "/release_task":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "test"}})
        if request.url.path == "/query_result":
            result = [{"file": "/v1/audio?path=test.wav", "seed_value": "42",
                       "metas": {"bpm": 110}, "dit_model": "acestep-v15-turbo"}]
            return httpx.Response(200, json={"code": 200, "data": [
                {"status": 1, "result": json.dumps(result)}]})
        if request.url.path == "/v1/audio":
            return httpx.Response(200, content=wav_bytes(), headers={"content-type": "audio/wav"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(main, "AcestepBackend", lambda path, url: AcestepBackend(
        path, url, transport=transport, poll_interval=0.01
    ))
    with TestClient(main.app) as client:
        health = client.get("/api/health").json()["backends"]
        assert health["music"] == "acestep" and health["music_available"] is True
        project = client.post("/api/projects", json={"name": "Real test"}).json()
        license_helpers.accept_model_license(client, "ace-step-1.5", project["id"])
        response = client.post("/api/songs", json={
            "project_id": project["id"], "prompt": "test song", "model_id": "ace-step-1.5",
            "instrumental": True, "params": {"duration_s": 10, "thinking": True, "seed": 42},
        })
        assert response.status_code == 201, response.text
        song = response.json()["song"]
        job = wait_for(client, response.json()["generation"]["id"], {"succeeded", "failed"})
        assert job["status"] == "succeeded", job
        assert submitted[0]["audio_duration"] == 10
        assert submitted[0]["lyrics"] == "[Instrumental]" and submitted[0]["thinking"] is True
        asset_id = json.loads(job["output_json"])["asset_id"]
        asset = client.get(f"/api/assets/{asset_id}").json()
        assert asset["metadata"]["backend"] == "acestep"
        assert asset["metadata"]["seed_value"] == "42"
        assert asset["metadata"]["metas"] == {"bpm": 110}
        assert asset["metadata"]["dit_model"] == "acestep-v15-turbo"
        assert client.get(f"/api/assets/{asset_id}/file").content == wav_bytes()
        export = client.post("/api/exports", json={"asset_id": asset_id, "format": "wav"}).json()
        assert client.get(f"/api/exports/{export['export_id']}/file").content == wav_bytes()
        provenance = json.loads(next(tmp_path.rglob(f"{export['export_id']}.json")).read_text())
        assert provenance["backend"] == "acestep" and provenance["mock"] is False
        version = client.post(f"/api/songs/{song['id']}/versions", json={
            "params": {"duration_s": 10, "seed": 43},
        }).json()
        assert wait_for(client, version["id"], {"succeeded", "failed"})["status"] == "succeeded"
        assert len(client.get(f"/api/songs/{song['id']}").json()["versions"]) == 2


def test_real_mode_float_wav_is_saved_as_pcm16_and_exported(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    upstream = float_wav_bytes(seconds=1.0)
    assert struct.unpack_from("<H", upstream, 20)[0] == 3
    submitted = []

    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(200, json={"code": 200, "data": {"avg_job_seconds": 10}})
        if request.url.path == "/release_task":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "float"}})
        if request.url.path == "/query_result":
            result = [{"file": "/v1/audio?path=float.wav", "seed_value": "11",
                       "metas": {"bpm": 100}, "dit_model": "acestep-v15-turbo"}]
            return httpx.Response(200, json={"code": 200, "data": [
                {"status": 1, "result": json.dumps(result)}]})
        if request.url.path == "/v1/audio":
            return httpx.Response(200, content=upstream, headers={"content-type": "audio/wav"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(main, "AcestepBackend", lambda path, url: AcestepBackend(
        path, url, transport=transport, poll_interval=0.01
    ))
    with TestClient(main.app) as client:
        project = client.post("/api/projects", json={"name": "Float WAV"}).json()
        license_helpers.accept_model_license(client, "ace-step-1.5", project["id"])
        response = client.post("/api/songs", json={
            "project_id": project["id"], "prompt": "float test", "model_id": "ace-step-1.5",
            "instrumental": True, "params": {"duration_s": 10, "thinking": False},
        })
        assert response.status_code == 201, response.text
        job = wait_for(client, response.json()["generation"]["id"], {"succeeded", "failed"})
        assert job["status"] == "succeeded", job
        assert submitted[0]["audio_duration"] == 10
        asset_id = json.loads(job["output_json"])["asset_id"]
        asset = client.get(f"/api/assets/{asset_id}").json()
        assert asset["metadata"]["backend"] == "acestep"
        assert asset["duration_s"] == 1.0
        saved = client.get(f"/api/assets/{asset_id}/file").content
        assert saved[:4] == b"RIFF" and saved[8:12] == b"WAVE"
        assert struct.unpack_from("<H", saved, 20)[0] == 1
        assert struct.unpack_from("<H", saved, 34)[0] == 16
        with wave.open(BytesIO(saved), "rb") as wav:
            assert (wav.getnchannels(), wav.getframerate(), wav.getnframes()) == (2, 48000, 48000)
            assert wav.getsampwidth() == 2
        export = client.post("/api/exports", json={"asset_id": asset_id, "format": "wav"}).json()
        exported = client.get(f"/api/exports/{export['export_id']}/file").content
        assert exported == saved
        provenance = json.loads(next(tmp_path.rglob(f"{export['export_id']}.json")).read_text())
        assert provenance["backend"] == "acestep" and provenance["mock"] is False


def test_xl_request_served_by_turbo_fails_without_asset(
    tmp_path, monkeypatch, synthetic_xl_license
):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    submitted = []
    audio_fetches = []

    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(200, json={"code": 200, "data": {"avg_job_seconds": 10}})
        if request.url.path == "/release_task":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "xl"}})
        if request.url.path == "/query_result":
            result = [{"file": "/v1/audio?path=xl.wav", "seed_value": "5151",
                       "metas": {"bpm": 110}, "dit_model": "acestep-v15-turbo"}]
            return httpx.Response(200, json={"code": 200, "data": [
                {"status": 1, "result": json.dumps(result)}]})
        if request.url.path == "/v1/audio":
            audio_fetches.append(request.url)
            return httpx.Response(200, content=wav_bytes(), headers={"content-type": "audio/wav"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(main, "AcestepBackend", lambda path, url: AcestepBackend(
        path, url, transport=transport, poll_interval=0.01
    ))
    with TestClient(main.app) as client:
        project = client.post("/api/projects", json={"name": "XL fallback"}).json()
        model = main.find_model(XL_MODEL_ID)
        assert main.snapshot_incomplete(model) is False
        accepted = client.post(
            f"/api/models/{XL_MODEL_ID}/accept-license",
            json={
                "license_hash": main.snapshot_digest(model),
                "project_id": project["id"],
                "confirmed": True,
            },
        )
        assert accepted.status_code == 200, accepted.text
        response = client.post("/api/songs", json={
            "project_id": project["id"], "prompt": "xl test", "model_id": XL_MODEL_ID,
            "instrumental": True, "params": {"duration_s": 10, "seed": 5151},
        })
        assert response.status_code == 201, response.text
        song_id = response.json()["song"]["id"]
        job = wait_for(client, response.json()["generation"]["id"], {"succeeded", "failed"})
        assert job["status"] == "failed", job
        assert job["error"] == (
            "ACE-Step used model 'acestep-v15-turbo' "
            "instead of requested 'acestep-v15-xl-turbo'"
        )
        assert submitted[0]["model"] == "acestep-v15-xl-turbo"
        assert audio_fetches == []
        assert client.get(f"/api/songs/{song_id}").json()["assets"] == []
        assert not list(tmp_path.rglob("output.wav"))


def test_unavailable_real_mode_does_not_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    monkeypatch.setattr(main, "AcestepBackend", lambda path, url: AcestepBackend(
        path, url, transport=transport
    ))
    with TestClient(main.app) as client:
        health = client.get("/api/health").json()["backends"]
        assert health["music"] == "acestep" and health["music_available"] is False
        project = client.post("/api/projects", json={"name": "Offline"}).json()
        license_helpers.accept_model_license(client, "ace-step-1.5", project["id"])
        response = client.post("/api/songs", json={
            "project_id": project["id"], "prompt": "test", "model_id": "ace-step-1.5",
        })
        assert response.status_code == 503
        assert "not available" in response.json()["error"]["message"]
        assert client.get("/api/songs", params={"project_id": project["id"]}).json()["total"] == 0


def test_optional_live_server_health(tmp_path):
    import asyncio
    import os

    import pytest

    url = os.environ.get("ACESTEP_API_URL")
    if not url:
        pytest.skip("Set ACESTEP_API_URL to opt in to the local live-server health test")
    backend = AcestepBackend(tmp_path / "unused.wav", url)
    if not asyncio.run(backend.is_available()):
        pytest.skip("Configured local ACE-Step server is not reachable")
    assert asyncio.run(backend.is_available())


def test_missing_upstream_task_fails_job_and_releases_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    tasks = []

    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if request.url.path == "/release_task":
            task_id = f"evicted-{len(tasks)}"
            tasks.append(task_id)
            return httpx.Response(200, json={"code": 200, "data": {"task_id": task_id}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            task_id = json.loads(request.content)["task_id_list"][0]
            missing = {"task_id": task_id, "result": "[]", "status": 0}
            return httpx.Response(200, json={"code": 200, "data": [missing]})
        raise AssertionError(f"Unexpected upstream call: {request.url.path}")

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(main, "AcestepBackend", lambda path, url: AcestepBackend(
        path, url, transport=transport, poll_interval=0.01
    ))
    with TestClient(main.app) as client:
        project = client.post("/api/projects", json={"name": "Evicted"}).json()
        license_helpers.accept_model_license(client, "ace-step-1.5", project["id"])
        song_ids = []
        for index in range(2):
            response = client.post("/api/songs", json={
                "project_id": project["id"], "prompt": f"evicted {index}",
                "model_id": "ace-step-1.5", "instrumental": True,
                "params": {"duration_s": 10},
            })
            assert response.status_code == 201, response.text
            song_ids.append(response.json()["song"]["id"])
            job = wait_for(client, response.json()["generation"]["id"], {"succeeded", "failed"})
            assert job["status"] == "failed", job
            assert job["error"] == (
                f"ACE-Step no longer recognizes task 'evicted-{index}'; "
                "it may have been evicted after a restart. Stop and retry."
            )
            assert client.get(f"/api/songs/{song_ids[-1]}").json()["assets"] == []
        assert tasks == ["evicted-0", "evicted-1"]


def test_invalid_backend_url_is_not_echoed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("ACESTEP_API_URL", "http://user:secret@localhost:8001")
    with TestClient(main.app) as client:
        health = client.get("/api/health")
        assert health.json()["backends"]["music_available"] is False
        assert "secret" not in health.text
        project = client.post("/api/projects", json={"name": "Invalid URL"}).json()
        license_helpers.accept_model_license(client, "ace-step-1.5", project["id"])
        response = client.post("/api/songs", json={
            "project_id": project["id"], "prompt": "test", "model_id": "ace-step-1.5",
        })
        assert response.status_code == 503 and "secret" not in response.text


def test_real_mode_cancel_stops_polling_locally(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"data": {"status": "ok"}})
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"data": {"task_id": "upstream"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            return httpx.Response(200, json={"data": [{"status": 0}]})
        raise AssertionError(f"Unexpected upstream call: {request.url.path}")

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(main, "AcestepBackend", lambda path, url: AcestepBackend(
        path, url, transport=transport, poll_interval=0.2
    ))
    with TestClient(main.app) as client:
        project = client.post("/api/projects", json={"name": "Cancel"}).json()
        license_helpers.accept_model_license(client, "ace-step-1.5", project["id"])
        response = client.post("/api/songs", json={
            "project_id": project["id"], "prompt": "test", "model_id": "ace-step-1.5",
            "params": {"duration_s": 10},
        })
        job_id = response.json()["generation"]["id"]
        for _ in range(100):
            if "/query_result" in paths:
                break
            time.sleep(0.01)
        assert "/query_result" in paths
        assert client.post(f"/api/generations/{job_id}/cancel").json()["cancelling"] is True
        assert wait_for(client, job_id, {"cancelled"})["status"] == "cancelled"
        count = paths.count("/query_result")
        time.sleep(0.3)
        assert paths.count("/query_result") == count
        assert all("cancel" not in path for path in paths)
