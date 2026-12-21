"""Phase 3: music vs separation model gates."""

import pytest
from fastapi.testclient import TestClient
from phase3_helpers import seed_song

from openmusic import main


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app) as client:
        yield client


def test_demucs_cannot_be_used_for_song_generation(client):
    project = client.post("/api/projects", json={"name": "Studio"}).json()
    response = client.post(
        "/api/songs",
        json={
            "project_id": project["id"],
            "title": "Bad model",
            "prompt": "should fail",
            "lyrics": "[Instrumental]",
            "instrumental": True,
            "model_id": "demucs-htdemucs",
            "params": {"duration_s": 30, "variants": 1},
        },
    )
    assert response.status_code == 422, response.text
    assert "separation model" in response.json()["error"]["message"]


def test_demucs_persona_preset_rejected(client):
    response = client.post(
        "/api/presets",
        json={
            "name": "Bad persona",
            "kind": "persona",
            "data": {
                "model_id": "demucs-htdemucs",
                "prompt": "nope",
            },
        },
    )
    assert response.status_code == 422, response.text
    assert "separation model" in response.json()["error"]["message"]


def test_song_create_accepts_reference_asset(client, tmp_path):
    project = client.post("/api/projects", json={"name": "Refs"}).json()
    seed = seed_song(project["id"], title="Reference")
    song = client.post(
        "/api/songs",
        json={
            "project_id": project["id"],
            "title": "With ref",
            "prompt": "styled",
            "lyrics": "[Instrumental]",
            "instrumental": True,
            "model_id": "ace-step-1.5",
            "reference_asset_id": seed["asset_id"],
            "params": {"duration_s": 30, "variants": 1},
        },
    )
    assert song.status_code == 201, song.text
    gen_id = song.json()["generation"]["id"]
    with main.Session(main.app.state.engine) as session:
        generation = session.get(main.Generation, gen_id)
        assert generation is not None
        request = main.MusicRequest.model_validate_json(generation.input_json)
    assert request.reference_asset_id == seed["asset_id"]
    assert request.reference_audio_path == seed["path"]