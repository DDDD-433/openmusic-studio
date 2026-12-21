"""Phase 3 acceptance: stem separation jobs, Demucs availability, and gating."""

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from phase3_helpers import FakeStemBackend, seed_song

from openmusic import main
from openmusic.backends.stems import DEMUCS_INSTALL_HINT

ALLOWED = {
    "enable_restricted_models": True,
    "commercial_mode": False,
    "allow_noncommercial": True,
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.delenv("OPENMUSIC_DEMUCS_PATH", raising=False)
    with TestClient(main.app) as client:
        yield client


def make_project(client, *, allowed=True):
    project = client.post("/api/projects", json={"name": "Stems"}).json()
    if allowed:
        response = client.patch(f"/api/projects/{project['id']}", json={"settings": ALLOWED})
        assert response.status_code == 200, response.text
    return project


def wait_stem(client, job_id, statuses, attempts=200):
    for _ in range(attempts):
        job = client.get(f"/api/stems/{job_id}").json()
        if job["status"] in statuses:
            return job
        time.sleep(0.02)
    pytest.fail("stem job timed out")


def install_fake(monkeypatch, backend):
    monkeypatch.setattr(main, "make_stem_backend", lambda: backend)


def test_stems_job_lifecycle_progress_and_assets(client, tmp_path, monkeypatch):
    project = make_project(client)
    seed = seed_song(project["id"], title="Separate me")
    fake = FakeStemBackend(delay=0.8)
    install_fake(monkeypatch, fake)

    response = client.post("/api/stems", json={"asset_id": seed["asset_id"], "model": "htdemucs"})
    assert response.status_code == 200, response.text
    job_id = response.json()["job_id"]

    seen = []
    for _ in range(100):
        job = client.get(f"/api/stems/{job_id}").json()
        seen.append((job["status"], job["progress"], job["stage"]))
        if job["progress"] == 42:
            break
        time.sleep(0.02)
    assert ("running", 42, "separating") in seen

    final = wait_stem(client, job_id, {"succeeded", "failed"})
    assert final["status"] == "succeeded", final
    assert final["progress"] == 100 and final["stage"] == "done"
    assert "error" not in final
    assert [stem["name"] for stem in final["stems"]] == ["vocals", "drums", "bass", "other"]

    source_bytes = Path(seed["path"]).read_bytes()
    for stem in final["stems"]:
        asset = client.get(f"/api/assets/{stem['asset_id']}").json()
        assert asset["kind"] == "stem"
        assert asset["mime"] == "audio/wav"
        assert asset["metadata"]["stem"] == stem["name"]
        assert asset["metadata"]["source_asset_id"] == seed["asset_id"]
        assert asset["metadata"]["model"] == "demucs-htdemucs"
        assert asset["duration_s"] == 0.5
        assert Path(asset["path"]).is_relative_to(tmp_path)
        assert client.get(f"/api/assets/{stem['asset_id']}/file").content == source_bytes

    assert len(fake.calls) == 1
    assert fake.calls[0][0] == seed["path"]
    assert client.get("/api/stems/missing").status_code == 404
    assert client.post("/api/stems", json={"asset_id": "missing"}).status_code == 404
    assert client.post(
        "/api/stems", json={"asset_id": seed["asset_id"], "model": "htdemucs_6s"}
    ).status_code == 422


def test_stems_registry_gating_default_commercial_blocks(client, monkeypatch):
    assert main.find_model("demucs-htdemucs")["tier"] == "B"
    assert main.find_model("demucs-htdemucs")["commercial_ok"] is False
    project = make_project(client, allowed=False)
    seed = seed_song(project["id"], title="Gated")
    fake = FakeStemBackend()
    install_fake(monkeypatch, fake)
    url = "/api/stems"

    blocked = client.post(url, json={"asset_id": seed["asset_id"]})
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["error"]["message"] == (
        "Enable restricted models before selecting this model"
    )
    assert main.app.state.stem_jobs == {}

    patch = client.patch(
        f"/api/projects/{project['id']}",
        json={"settings": {"enable_restricted_models": True}},
    )
    assert patch.status_code == 200
    noncommercial = client.post(url, json={"asset_id": seed["asset_id"]})
    assert noncommercial.status_code == 403, noncommercial.text
    assert noncommercial.json()["error"]["message"] == (
        "Model is restricted to noncommercial use"
    )

    patch = client.patch(f"/api/projects/{project['id']}", json={"settings": ALLOWED})
    assert patch.status_code == 200
    allowed = client.post(url, json={"asset_id": seed["asset_id"]})
    assert allowed.status_code == 200, allowed.text
    final = wait_stem(client, allowed.json()["job_id"], {"succeeded", "failed"})
    assert final["status"] == "succeeded", final
    assert len(final["stems"]) == 4
    assert len(fake.calls) == 1


def test_stems_missing_demucs_reports_system_state_and_409(client, tmp_path, monkeypatch):
    project = make_project(client)
    seed = seed_song(project["id"], title="No demucs")
    missing = tmp_path / "missing-demucs"
    monkeypatch.setenv("OPENMUSIC_DEMUCS_PATH", str(missing))

    system = client.get("/api/system").json()
    assert system["demucs"] == {
        "found": False,
        "path": None,
        "hint": DEMUCS_INSTALL_HINT,
    }
    assert "pip install demucs" in system["demucs"]["hint"]

    response = client.post("/api/stems", json={"asset_id": seed["asset_id"]})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["message"] == DEMUCS_INSTALL_HINT
    assert main.app.state.stem_jobs == {}


def test_stems_failure_path_cleans_up_files_and_rows(client, tmp_path, monkeypatch):
    project = make_project(client)
    seed = seed_song(project["id"], title="Will fail")
    fake = FakeStemBackend(fail=True)
    install_fake(monkeypatch, fake)

    response = client.post("/api/stems", json={"asset_id": seed["asset_id"]})
    assert response.status_code == 200, response.text
    failed = wait_stem(client, response.json()["job_id"], {"succeeded", "failed"})
    assert failed["status"] == "failed", failed
    assert failed["error"] == "demucs exploded"
    assert failed["stems"] == []

    assert sorted(tmp_path.rglob("*.wav")) == [Path(seed["path"])]
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.Asset).where(main.Asset.kind == "stem")).all() == []
    stems_dir = tmp_path / "projects" / project["id"] / "songs" / seed["song_id"] / "stems"
    assert not stems_dir.exists()


def test_stems_runs_one_job_at_a_time(client, monkeypatch):
    project = make_project(client)
    seed = seed_song(project["id"], title="Queue me")
    fake = FakeStemBackend(delay=0.8)
    install_fake(monkeypatch, fake)

    first = client.post("/api/stems", json={"asset_id": seed["asset_id"]}).json()["job_id"]
    for _ in range(100):
        first_state = client.get(f"/api/stems/{first}").json()
        if first_state["status"] == "running":
            break
        time.sleep(0.01)
    assert first_state["status"] == "running"

    second = client.post("/api/stems", json={"asset_id": seed["asset_id"]}).json()["job_id"]
    queued = client.get(f"/api/stems/{second}").json()
    assert queued["status"] == "queued"
    assert queued["progress"] == 0
    assert len(fake.calls) == 1

    for job_id in (first, second):
        final = wait_stem(client, job_id, {"succeeded", "failed"})
        assert final["status"] == "succeeded", final
    assert len(fake.calls) == 2


def test_stem_export_of_export_asset_is_rejected(client, monkeypatch):
    project = make_project(client)
    seed = seed_song(project["id"], title="Export kind")
    install_fake(monkeypatch, FakeStemBackend())
    export = client.post(
        "/api/exports", json={"asset_id": seed["asset_id"], "format": "wav"}
    ).json()
    response = client.post("/api/stems", json={"asset_id": export["export_id"]})
    assert response.status_code == 422
