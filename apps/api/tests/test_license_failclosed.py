"""Real ACE-Step music generation must fail closed on unverified license snapshots."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from openmusic import main
from openmusic.backends.mock import MockBackend

XL_MODEL_ID = "ace-step-1.5-xl"
COMPLETE_MODEL_ID = "ace-step-1.5"
UNVERIFIED_TERMS = ("license snapshot", "verified")


class OfflineAcestepBackend(MockBackend):
    """No-network ACE-Step stand-in: the license gate, not the backend, is under test."""

    name = "acestep"

    def __init__(self, output_path: Path, url: str | None = None) -> None:
        super().__init__(output_path)
        self.url = url


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")

    async def backend_available(*_args, **_kwargs):
        return None

    monkeypatch.setattr(main, "ensure_backend", backend_available)
    monkeypatch.setattr(main, "AcestepBackend", OfflineAcestepBackend)
    with TestClient(main.app) as test_client:
        yield test_client


def create_project(client: TestClient, name: str = "License gate") -> dict:
    response = client.post("/api/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def song_body(project_id: str, model_id: str = XL_MODEL_ID) -> dict:
    return {
        "project_id": project_id,
        "prompt": "license gate",
        "model_id": model_id,
        "params": {"duration_s": 1},
    }


def assert_unverified_license(response) -> None:
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "request_error"
    message = error["message"].lower()
    for term in UNVERIFIED_TERMS:
        assert term in message, message


def accept_complete_model(client: TestClient, project_id: str) -> None:
    model = main.find_model(COMPLETE_MODEL_ID)
    response = client.post(
        f"/api/models/{COMPLETE_MODEL_ID}/accept-license",
        json={
            "license_hash": main.snapshot_digest(model),
            "project_id": project_id,
            "confirmed": True,
        },
    )
    assert response.status_code == 200, response.text


def test_xl_fresh_project_create_fails_closed(client: TestClient):
    project = create_project(client)
    response = client.post("/api/songs", json=song_body(project["id"]))

    assert_unverified_license(response)
    assert client.get("/api/songs", params={"project_id": project["id"]}).json()["total"] == 0


def test_missing_snapshot_fails_closed_even_with_acceptance(client: TestClient, monkeypatch):
    project = create_project(client)
    accept_complete_model(client, project["id"])
    model = dict(
        main.find_model(COMPLETE_MODEL_ID),
        license_snapshot="licenses/missing-license-snapshot.txt",
    )
    monkeypatch.setattr(main, "registry", lambda: [model])

    response = client.post("/api/songs", json=song_body(project["id"], COMPLETE_MODEL_ID))

    assert_unverified_license(response)
    assert client.get("/api/songs", params={"project_id": project["id"]}).json()["total"] == 0


def test_tampered_snapshot_fails_closed_even_with_acceptance(
    client: TestClient, monkeypatch, tmp_path
):
    project = create_project(client)
    accept_complete_model(client, project["id"])
    source = main.snapshot_path(main.find_model(COMPLETE_MODEL_ID))
    tampered = tmp_path / "tampered-license.txt"
    tampered.write_text(
        source.read_text(encoding="utf-8") + "\nTAMPERED ARCHIVE\n", encoding="utf-8"
    )
    monkeypatch.setattr(main, "snapshot_path", lambda _model: tampered)

    response = client.post("/api/songs", json=song_body(project["id"], COMPLETE_MODEL_ID))

    assert_unverified_license(response)
    assert client.get("/api/songs", params={"project_id": project["id"]}).json()["total"] == 0


def test_complete_snapshot_requires_matching_project_and_hash(client: TestClient):
    accepted_project = create_project(client, "Accepted")
    other_project = create_project(client, "Other")

    denied = client.post(
        "/api/songs", json=song_body(other_project["id"], COMPLETE_MODEL_ID)
    )
    assert denied.status_code == 409
    assert "Accept the current archived license" in denied.text

    accept_complete_model(client, accepted_project["id"])
    denied_other = client.post(
        "/api/songs", json=song_body(other_project["id"], COMPLETE_MODEL_ID)
    )
    assert denied_other.status_code == 409
    assert "Accept the current archived license" in denied_other.text

    with Session(main.app.state.engine) as session:
        session.add(
            main.LicenseAcceptance(
                model_id=COMPLETE_MODEL_ID,
                project_id=other_project["id"],
                license_hash="sha256:" + "0" * 64,
            )
        )
        session.commit()
    denied_stale = client.post(
        "/api/songs", json=song_body(other_project["id"], COMPLETE_MODEL_ID)
    )
    assert denied_stale.status_code == 409
    assert "Accept the current archived license" in denied_stale.text

    accept_complete_model(client, other_project["id"])
    allowed = client.post(
        "/api/songs", json=song_body(other_project["id"], COMPLETE_MODEL_ID)
    )
    assert allowed.status_code == 201, allowed.text
    client.post(f"/api/generations/{allowed.json()['generation']['id']}/cancel")


def test_regenerate_existing_song_rechecks_gate(client: TestClient, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    project = create_project(client)
    created = client.post("/api/songs", json=song_body(project["id"]))
    assert created.status_code == 201, created.text
    song_id = created.json()["song"]["id"]
    client.post(f"/api/generations/{created.json()['generation']['id']}/cancel")
    versions_before = len(client.get(f"/api/songs/{song_id}").json()["versions"])

    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    retry = client.post(
        f"/api/songs/{song_id}/versions", json={"params": {"duration_s": 1}}
    )

    assert_unverified_license(retry)
    assert len(client.get(f"/api/songs/{song_id}").json()["versions"]) == versions_before


def test_mock_generation_remains_available_without_verified_snapshot(
    client: TestClient, monkeypatch
):
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    project = create_project(client)
    response = client.post("/api/songs", json=song_body(project["id"]))

    assert response.status_code == 201, response.text
    client.post(f"/api/generations/{response.json()['generation']['id']}/cancel")
