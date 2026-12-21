"""Phase 3 acceptance: preset CRUD, kind shapes, and persona registry checks."""

import pytest
from fastapi.testclient import TestClient

from openmusic import main


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app) as client:
        yield client


STYLE = {
    "name": "Dreamy synthwave",
    "kind": "style",
    "data": {
        "prompt": "dreamy synthwave with analog pads",
        "params": {"duration_s": 30, "bpm": 100, "variants": 2, "thinking": True},
    },
}
LYRICS = {
    "name": "Chorus template",
    "kind": "lyrics",
    "data": {"lyrics": "[Chorus]\nWe are the midnight signal"},
}
PERSONA = {
    "name": "Warm baritone",
    "kind": "persona",
    "data": {
        "model_id": "ace-step-1.5",
        "prompt": "warm baritone lead with rasp",
        "seed": 42,
        "params": {"bpm": 90},
        "reference_asset_id": "a_reference",
    },
}


def test_preset_crud_and_kind_shapes(client):
    style = client.post("/api/presets", json=STYLE)
    assert style.status_code == 201, style.text
    style_row = style.json()
    assert set(style_row) == {"id", "name", "kind", "data", "created_at"}
    assert style_row["kind"] == "style"
    assert style_row["data"] == STYLE["data"]

    lyrics = client.post("/api/presets", json=LYRICS)
    assert lyrics.status_code == 201, lyrics.text
    assert lyrics.json()["data"] == LYRICS["data"]

    persona = client.post("/api/presets", json=PERSONA)
    assert persona.status_code == 201, persona.text
    assert persona.json()["data"]["model_id"] == "ace-step-1.5"
    assert persona.json()["data"]["reference_asset_id"] == "a_reference"

    everything = client.get("/api/presets").json()
    assert everything["total"] == 3
    assert [item["kind"] for item in everything["items"]] == ["style", "lyrics", "persona"]
    for kind, expected in (("style", STYLE), ("lyrics", LYRICS), ("persona", PERSONA)):
        filtered = client.get("/api/presets", params={"kind": kind}).json()
        assert filtered["total"] == 1
        assert filtered["items"][0]["name"] == expected["name"]

    renamed = client.patch(f"/api/presets/{style_row['id']}", json={"name": "Neon dreams"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Neon dreams"
    assert renamed.json()["data"] == STYLE["data"]

    updated = client.patch(
        f"/api/presets/{persona.json()['id']}",
        json={"data": {**PERSONA["data"], "prompt": "bright tenor", "seed": 7}},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["prompt"] == "bright tenor"
    assert updated.json()["data"]["seed"] == 7

    assert client.patch(f"/api/presets/{style_row['id']}", json={"name": None}).status_code == 422
    assert (
        client.patch(f"/api/presets/{style_row['id']}", json={"kind": "lyrics"}).status_code
        == 422
    )
    assert client.patch(f"/api/presets/{style_row['id']}", json={"nope": 1}).status_code == 422
    assert client.patch("/api/presets/missing", json={"name": "x"}).status_code == 404

    assert client.delete(f"/api/presets/{style_row['id']}").json() == {"deleted": True}
    assert client.delete(f"/api/presets/{style_row['id']}").status_code == 404
    assert client.get("/api/presets").json()["total"] == 2


def test_preset_validation_and_persona_registry_check(client):
    for body in (
        {"kind": "style", "data": STYLE["data"]},
        {"name": "x", "data": STYLE["data"]},
        {"name": "x", "kind": "style"},
        {"name": "", "kind": "style", "data": STYLE["data"]},
        {"name": "x", "kind": "bogus", "data": STYLE["data"]},
        {"name": "x", "kind": "style", "data": {"prompt": ""}},
        {"name": "x", "kind": "style", "data": {"prompt": "p", "params": {"variants": 9}}},
        {"name": "x", "kind": "style", "data": {"prompt": "p", "params": {"duration_s": 0}}},
        {"name": "x", "kind": "style", "data": {"prompt": "p", "nope": True}},
        {"name": "x", "kind": "lyrics", "data": {"lyrics": "la", "extra": 1}},
        {"name": "x", "kind": "persona", "data": {"prompt": "p"}},
        {"name": "x", "kind": "persona", "data": {"model_id": "ace-step-1.5"}},
        {
            "name": "x",
            "kind": "persona",
            "data": {"model_id": "ace-step-1.5", "prompt": "p", "seed": -1},
        },
        {
            "name": "x",
            "kind": "persona",
            "data": {"model_id": "ace-step-1.5", "prompt": "p", "params": {"bpm": 10}},
        },
        {"name": "x", "kind": "style", "data": {"prompt": "p"}, "extra": 1},
    ):
        assert client.post("/api/presets", json=body).status_code == 422, body

    unknown = client.post(
        "/api/presets",
        json={
            "name": "Ghost",
            "kind": "persona",
            "data": {"model_id": "not-a-model", "prompt": "p"},
        },
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["message"] == "Model not found"

    saved = client.post("/api/presets", json=PERSONA).json()
    assert (
        client.patch(
            f"/api/presets/{saved['id']}",
            json={"data": {**PERSONA["data"], "model_id": "not-a-model"}},
        ).status_code
        == 404
    )
    assert client.get("/api/presets", params={"kind": "bogus"}).status_code == 422


def test_presets_persist_across_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app) as first:
        created = first.post("/api/presets", json=LYRICS).json()
    with TestClient(main.app) as second:
        items = second.get("/api/presets").json()["items"]
        assert [item["id"] for item in items] == [created["id"]]
        assert items[0]["data"] == LYRICS["data"]
