import json
import time
import wave
from io import BytesIO
from pathlib import Path

import license_helpers
import pytest
from fastapi.testclient import TestClient

from openmusic.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(app) as client:
        yield client


def create(client, **overrides):
    project = client.post("/api/projects", json={"name": "Demo"}).json()
    body = {
        "project_id": project["id"],
        "prompt": "warm indie",
        "model_id": "ace-step-1.5",
        "params": {"duration_s": 1},
    }
    body.update(overrides)
    license_helpers.accept_model_license(client, body["model_id"], project["id"])
    return project, client.post("/api/songs", json=body)


def wait(client, job_id):
    for _ in range(100):
        job = client.get(f"/api/generations/{job_id}").json()
        if job["status"] in ("succeeded", "failed", "cancelled"):
            return job
        time.sleep(0.1)
    pytest.fail("job timed out")


def test_loop_export_and_versions(client, tmp_path):
    project, response = create(client)
    assert response.status_code == 201, response.text
    song, job = response.json()["song"], response.json()["generation"]
    assert client.get("/api/projects").json()["total"] == 1
    assert (
        client.patch(
            f"/api/projects/{project['id']}", json={"settings": {"commercial_mode": False}}
        ).json()["settings"]["commercial_mode"]
        is False
    )
    changed = client.patch(f"/api/songs/{song['id']}", json={"title": "Changed"})
    assert changed.json()["title"] == "Changed"
    events = client.get(f"/api/generations/{job['id']}/events")
    assert "event: progress" in events.text and "event: done" in events.text
    completed = wait(client, job["id"])
    assert completed["status"] == "succeeded"
    asset_id = json.loads(completed["output_json"])["asset_id"]
    audio = client.get(f"/api/assets/{asset_id}/file")
    with wave.open(BytesIO(audio.content)) as wav:
        assert wav.getnchannels() == 1 and wav.getnframes() == 8000
    partial = client.get(f"/api/assets/{asset_id}/file", headers={"Range": "bytes=0-9"})
    assert partial.status_code == 206
    export = client.post("/api/exports", json={"asset_id": asset_id, "format": "wav"}).json()
    assert client.get(f"/api/exports/{export['export_id']}/file").content == audio.content
    sidecar = next(tmp_path.rglob(f"{export['export_id']}.json"))
    provenance = json.loads(sidecar.read_text())
    assert provenance["prompt"] == "warm indie" and provenance["backend"] == "mock"
    version = client.post(
        f"/api/songs/{song['id']}/versions", json={"params": {"duration_s": 1, "seed": 123}}
    ).json()
    assert version["version"] == 2
    assert client.post(f"/api/generations/{version['id']}/cancel").json()["cancelling"]
    assert wait(client, version["id"])["status"] == "cancelled"
    assert "cancelled" in client.get(f"/api/generations/{version['id']}/events").text
    assert len(client.get(f"/api/songs/{song['id']}").json()["versions"]) == 2
    assert client.delete(f"/api/projects/{project['id']}").json()["deleted"]
    assert client.get(f"/api/songs/{song['id']}").status_code == 404


def test_gate_and_validation(client):
    project, response = create(client, model_id="stable-audio-3-small")
    assert response.status_code == 403
    pid = project["id"]
    assert (
        client.patch(
            f"/api/projects/{pid}",
            json={"settings": {"enable_restricted_models": True, "annual_revenue": 1000000}},
        ).status_code
        == 200
    )
    body = {"project_id": pid, "prompt": "test", "model_id": "stable-audio-3-small"}
    assert client.post("/api/songs", json=body).status_code == 403
    body["model_id"] = "yue2-3b"
    assert client.post("/api/songs", json=body).status_code == 403
    assert (
        client.patch(
            f"/api/projects/{pid}",
            json={"settings": {"commercial_mode": False, "allow_noncommercial": True}},
        ).status_code
        == 200
    )
    assert client.post("/api/songs", json=body).status_code == 201
    body["params"] = {"duration_s": -1}
    assert client.post("/api/songs", json=body).status_code == 422
    assert client.get("/api/models").json()["items"][0]["license"]["commercial_ok"]
    assert client.get("/api/assets/../../db.sqlite/file").status_code == 404


def test_persistence(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(app) as first:
        project_id = first.post("/api/projects", json={"name": "Saved"}).json()["id"]
    with TestClient(app) as second:
        assert second.get(f"/api/projects/{project_id}").json()["name"] == "Saved"
    assert Path(tmp_path / "db.sqlite").exists()


def test_territory_and_mau_gates():
    from fastapi import HTTPException

    from openmusic.main import Settings, check_model

    model = {"tier": "A", "commercial_ok": True, "mau_cap": 100, "territory_exclusions": ["US"]}
    with pytest.raises(HTTPException):
        check_model(model, Settings(country="us"))
    with pytest.raises(HTTPException):
        check_model(model, Settings(mau=100))
    check_model(model, Settings(mau=99, country="GB"))


def test_delete_running_job(client, tmp_path):
    _, response = create(client)
    song = response.json()["song"]
    job = response.json()["generation"]
    assert client.delete(f"/api/songs/{song['id']}").status_code == 200
    assert client.get(f"/api/generations/{job['id']}").status_code == 404
    assert not list(tmp_path.rglob("*.wav"))


def test_jobs_wait_in_queue(client):
    _, response = create(client)
    song_id = response.json()["song"]["id"]
    first_id = response.json()["generation"]["id"]
    second = client.post(
        f"/api/songs/{song_id}/versions", json={"params": {"duration_s": 1}}
    ).json()
    assert client.get(f"/api/generations/{first_id}").json()["status"] == "running"
    assert client.get(f"/api/generations/{second['id']}").json()["status"] == "queued"
    client.post(f"/api/generations/{second['id']}/cancel")
    client.post(f"/api/generations/{first_id}/cancel")
    assert wait(client, second["id"])["status"] == "cancelled"


def test_delete_project_with_completed_and_running_songs(client):
    project, response = create(client)
    assert wait(client, response.json()["generation"]["id"])["status"] == "succeeded"
    second = client.post("/api/songs", json={
        "project_id": project["id"], "prompt": "another", "model_id": "ace-step-1.5",
        "params": {"duration_s": 1},
    })
    assert second.status_code == 201
    assert client.delete(f"/api/projects/{project['id']}").status_code == 200


def test_delete_queued_song_does_not_wait_for_active_job(client):
    project, response = create(client)
    second = client.post("/api/songs", json={
        "project_id": project["id"], "prompt": "another", "model_id": "ace-step-1.5",
        "params": {"duration_s": 1},
    }).json()
    started = time.monotonic()
    assert client.delete(f"/api/songs/{second['song']['id']}").status_code == 200
    assert time.monotonic() - started < 1.5
    client.post(f"/api/generations/{response.json()['generation']['id']}/cancel")


def test_reject_infinite_revenue(client):
    project = client.post("/api/projects", json={"name": "Demo"}).json()
    response = client.patch(f"/api/projects/{project['id']}", json={
        "settings": {"annual_revenue": "Infinity"},
    })
    assert response.status_code == 422
    license_helpers.accept_model_license(client, "ace-step-1.5", project["id"])
    assert client.post("/api/songs", json={
        "project_id": project["id"], "prompt": "test", "model_id": "ace-step-1.5",
    }).status_code == 201


def test_all_license_snapshots_are_served_and_flagged(client):
    import hashlib

    from openmusic import main

    models = client.get("/api/models").json()["items"]
    assert len(models) == len(main.registry()) >= 8
    for model in models:
        response = client.get(f"/api/licenses/{model['id']}")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert model["name"] in response.text
        assert model["weights_license"] in response.text
        assert model["license_url"] in response.text
        if model["id"] == "ace-step-1.5":
            assert model["license_snapshot_incomplete"] is False
            assert "REPLACE WITH FULL LICENSE TEXT BEFORE SHIPPING" not in response.text.upper()
            served = response.content.replace(b"\r\n", b"\n")
            digest = "sha256:" + hashlib.sha256(served).hexdigest()
            project = client.post("/api/projects", json={"name": "Lic"}).json()
            assert client.post(
                f"/api/models/{model['id']}/accept-license",
                json={
                    "license_hash": digest,
                    "project_id": project["id"],
                    "confirmed": True,
                },
            ).status_code == 200
            continue
        assert "INCOMPLETE — REPLACE WITH FULL LICENSE TEXT BEFORE SHIPPING" in response.text
        assert model["license_snapshot_incomplete"] is True
        digest = "sha256:" + hashlib.sha256(response.content).hexdigest()
        project = client.post("/api/projects", json={"name": "Lic2"}).json()
        assert client.post(
            f"/api/models/{model['id']}/accept-license",
            json={
                "license_hash": digest,
                "project_id": project["id"],
                "confirmed": True,
            },
        ).status_code == 409


def test_missing_snapshot_returns_not_found_and_model_list_survives(client, monkeypatch):
    from openmusic import main

    model = dict(main.registry()[0], license_snapshot="licenses/missing.txt")
    monkeypatch.setattr(main, "registry", lambda: [model])
    response = client.get(f"/api/licenses/{model['id']}")
    assert response.status_code == 404
    assert client.get("/api/models").json()["items"][0]["license_snapshot_incomplete"] is True


def test_noncommercial_opt_in_warns_and_commercial_mode_blocks(client):
    project = client.post("/api/projects", json={"name": "Gate"}).json()
    pid = project["id"]
    body = {"project_id": pid, "prompt": "test", "model_id": "yue2-3b",
            "params": {"duration_s": 1}}
    client.patch(f"/api/projects/{pid}", json={"settings": {
        "enable_restricted_models": True, "allow_noncommercial": True,
    }})
    assert client.post("/api/songs", json=body).status_code == 403
    levo = {**body, "model_id": "levo-2"}
    assert client.post("/api/songs", json=levo).status_code == 403
    client.patch(f"/api/projects/{pid}", json={"settings": {"commercial_mode": False}})
    allowed = client.post("/api/songs", json=body)
    assert allowed.status_code == 201
    assert "non-commercial" in allowed.json()["warnings"][0].lower()
    client.post(f"/api/generations/{allowed.json()['generation']['id']}/cancel")


def test_license_caps_territory_and_tier_a():
    from fastapi import HTTPException

    from openmusic.main import Settings, check_model, registry

    model = {"tier": "B", "commercial_ok": True, "revenue_cap_usd": 100,
             "mau_cap": 100, "territory_exclusions": ["US"]}
    base = {"enable_restricted_models": True}
    for override in ({"annual_revenue": 101}, {"mau": 101}, {"country": "us"}):
        with pytest.raises(HTTPException) as exc:
            check_model(model, Settings(**base, **override))
        assert exc.value.status_code == 403
    check_model(model, Settings(**base, annual_revenue=99, mau=99, country="GB"))
    for tier_a in (m for m in registry() if m["tier"] == "A"):
        check_model(tier_a, Settings())
        check_model(tier_a, Settings(annual_revenue=10000000, mau=10000000, country="US"))
