"""Phase 2 acceptance tests: edit operations, batch variants, version management."""

import json
import sqlite3
import struct
import time
import wave
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openmusic.backends.mock import MockBackend
from openmusic.main import app

DURATION = 2
SECOND_BYTES = 8000 * 2  # 8 kHz mono PCM16


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(app) as client:
        yield client


def create(client, **overrides):
    project = client.post("/api/projects", json={"name": "Phase 2"}).json()
    body = {
        "project_id": project["id"],
        "prompt": "warm indie",
        "model_id": "ace-step-1.5",
        "params": {"duration_s": DURATION},
    }
    body.update(overrides)
    response = client.post("/api/songs", json=body)
    assert response.status_code == 201, response.text
    payload = response.json()
    return payload["song"], payload["generation"]


def wait(client, job_id):
    for _ in range(200):
        job = client.get(f"/api/generations/{job_id}").json()
        if job["status"] in ("succeeded", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    pytest.fail("job timed out")


def completed_song(client):
    song, job = create(client)
    done = wait(client, job["id"])
    assert done["status"] == "succeeded", done
    detail = client.get(f"/api/songs/{song['id']}").json()
    assets = sorted(
        (asset for asset in detail["assets"] if asset["generation_id"] == job["id"]),
        key=lambda asset: asset["metadata"]["variant"],
    )
    return song, done, assets


def data_offset(raw):
    position = 12
    while position + 8 <= len(raw):
        chunk = raw[position : position + 4]
        size = struct.unpack_from("<I", raw, position + 4)[0]
        if chunk == b"data":
            return position + 8
        position += 8 + size + (size & 1)
    raise AssertionError("WAV has no data chunk")


def asset_id_of(client, job):
    return json.loads(job["output_json"])["asset_id"]


def test_batch_variants_create_three_assets(client, tmp_path):
    song, job = create(client, params={"duration_s": 1, "variants": 3})
    done = wait(client, job["id"])
    assert done["status"] == "succeeded", done
    output = json.loads(done["output_json"])
    assert len(output["asset_ids"]) == 3
    assert output["asset_id"] == output["asset_ids"][0]
    assert len(set(output["asset_ids"])) == 3
    detail = client.get(f"/api/songs/{song['id']}").json()
    assert len(detail["versions"]) == 1
    assets = sorted(
        (asset for asset in detail["assets"] if asset["generation_id"] == job["id"]),
        key=lambda asset: asset["metadata"]["variant"],
    )
    assert len(assets) == 3
    assert [asset["id"] for asset in assets] == output["asset_ids"]
    assert [asset["metadata"]["variant"] for asset in assets] == [0, 1, 2]
    assert len({asset["metadata"]["seed"] for asset in assets}) == 3
    contents = {client.get(f"/api/assets/{asset['id']}/file").content for asset in assets}
    assert len(contents) == 3
    names = sorted(path.name for path in tmp_path.rglob("*.wav"))
    assert names == ["output.variant-1.wav", "output.variant-2.wav", "output.wav"]
    events = client.get(f"/api/generations/{job['id']}/events").text
    lines = [line[6:] for line in events.splitlines() if line.startswith("data: ")]
    payload = json.loads(lines[-1])
    assert payload["asset_id"] == output["asset_id"]
    assert payload["asset_ids"] == output["asset_ids"]
    assert "event: done" in events


def test_export_sidecar_uses_exported_take_seed(client, tmp_path):
    _, job = create(client, params={"duration_s": 1, "variants": 3})
    done = wait(client, job["id"])
    assert done["status"] == "succeeded", done
    asset_ids = json.loads(done["output_json"])["asset_ids"]
    take = client.get(f"/api/assets/{asset_ids[2]}").json()
    assert take["metadata"]["variant"] == 2
    export = client.post(
        "/api/exports", json={"asset_id": asset_ids[2], "format": "wav"}
    ).json()
    sidecar = next(tmp_path.rglob(f"{export['export_id']}.json"))
    provenance = json.loads(sidecar.read_text())
    assert provenance["seed"] == take["metadata"]["seed"]
    assert provenance["seed"] != done["seed"]
    assert provenance["metadata"] == take["metadata"]


def test_batch_variants_on_new_versions(client):
    song, done, _ = completed_song(client)
    version = client.post(
        f"/api/songs/{song['id']}/versions",
        json={"params": {"duration_s": 1, "variants": 2}},
    ).json()
    finished = wait(client, version["id"])
    assert finished["status"] == "succeeded", finished
    output = json.loads(finished["output_json"])
    assert len(output["asset_ids"]) == 2
    detail = client.get(f"/api/songs/{song['id']}").json()
    assets = [asset for asset in detail["assets"] if asset["generation_id"] == version["id"]]
    assert [asset["metadata"]["variant"] for asset in assets] == [0, 1]
    assert len(detail["versions"]) == 2


def test_variants_bounds(client):
    project = client.post("/api/projects", json={"name": "Bounds"}).json()
    body = {
        "project_id": project["id"],
        "prompt": "bounds",
        "model_id": "ace-step-1.5",
        "params": {"duration_s": 1, "variants": 0},
    }
    assert client.post("/api/songs", json=body).status_code == 422
    body["params"] = {"duration_s": 1, "variants": 9}
    assert client.post("/api/songs", json=body).status_code == 422
    song, job = create(client)
    client.post(f"/api/generations/{job['id']}/cancel")
    assert (
        client.post(
            f"/api/songs/{song['id']}/versions",
            json={"params": {"duration_s": 1, "variants": 0}},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/songs/{song['id']}/versions",
            json={"params": {"duration_s": 1, "variants": 9}},
        ).status_code
        == 422
    )


def test_repaint_without_source_is_409(client):
    song, job = create(client)
    assert client.post(f"/api/generations/{job['id']}/cancel").json()["cancelling"]
    assert wait(client, job["id"])["status"] == "cancelled"
    response = client.post(
        f"/api/songs/{song['id']}/repaint", json={"start_s": 0.0, "end_s": 1.0}
    )
    assert response.status_code == 409
    assert "no audio" in response.json()["error"]["message"]


def test_repaint_splices_only_the_selected_region(client):
    song, done, assets = completed_song(client)
    source = assets[0]
    original = Path(source["path"]).read_bytes()
    offset = data_offset(original)
    url = f"/api/songs/{song['id']}/repaint"
    unknown = client.post(
        url, json={"start_s": 0.0, "end_s": 1.0, "source_asset_id": "missing"}
    )
    assert unknown.status_code == 404
    assert client.post(url, json={"start_s": 1.0, "end_s": 1.0}).status_code == 422
    assert client.post(url, json={"start_s": 2.0, "end_s": 1.0}).status_code == 422
    assert client.post(url, json={"start_s": 0.5, "end_s": 3.0}).status_code == 422
    assert client.post(url, json={"start_s": -1.0, "end_s": 1.0}).status_code == 422
    response = client.post(
        url,
        json={
            "start_s": 0.5,
            "end_s": 1.0,
            "prompt": "smooth piano transition",
            "source_asset_id": source["id"],
        },
    )
    assert response.status_code == 201, response.text
    job = response.json()
    assert job["version"] == 2
    request = json.loads(job["input_json"])
    assert request["task"] == "repaint"
    assert request["reference_audio_path"] == source["path"]
    assert (request["repaint_start_s"], request["repaint_end_s"]) == (0.5, 1.0)
    assert request["duration_s"] == DURATION
    finished = wait(client, job["id"])
    assert finished["status"] == "succeeded", finished
    asset_id = asset_id_of(client, finished)
    output = client.get(f"/api/assets/{asset_id}/file").content
    assert len(output) == len(original)
    start_byte = offset + SECOND_BYTES // 2
    end_byte = offset + SECOND_BYTES
    assert output[:start_byte] == original[:start_byte]
    assert output[end_byte:] == original[end_byte:]
    assert output[start_byte:end_byte] != original[start_byte:end_byte]
    assert client.get(f"/api/assets/{asset_id}").json()["duration_s"] == DURATION
    detail = client.get(f"/api/songs/{song['id']}").json()
    assert len(detail["versions"]) == 2


def test_extend_appends_playable_audio(client):
    song, done, assets = completed_song(client)
    source = assets[0]
    response = client.post(
        f"/api/songs/{song['id']}/extend",
        json={"extra_s": 1, "prompt": "continue with a bigger chorus"},
    )
    assert response.status_code == 201, response.text
    job = response.json()
    assert job["version"] == 2
    request = json.loads(job["input_json"])
    assert request["task"] == "extend" and request["extend_by_s"] == 1
    assert request["reference_audio_path"] == source["path"]
    finished = wait(client, job["id"])
    assert finished["status"] == "succeeded", finished
    asset_id = asset_id_of(client, finished)
    content = client.get(f"/api/assets/{asset_id}/file").content
    with wave.open(BytesIO(content), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 8000)
        assert wav.getnframes() == (DURATION + 1) * 8000
        extended = wav.readframes(wav.getnframes())
    with wave.open(BytesIO(Path(source["path"]).read_bytes()), "rb") as wav:
        original = wav.readframes(wav.getnframes())
    assert extended[: len(original)] == original
    assert extended[len(original) :] != original[: len(extended) - len(original)]
    assert client.get(f"/api/assets/{asset_id}").json()["duration_s"] == DURATION + 1


def test_extend_rejected_for_acestep_without_base_model(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(app) as client:
        song, done, _ = completed_song(client)
        monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
        monkeypatch.setenv("ACESTEP_API_URL", "http://127.0.0.1:1")
        response = client.post(f"/api/songs/{song['id']}/extend", json={"extra_s": 5})
        assert response.status_code == 409, response.text
        assert response.json()["error"]["message"] == (
            "Extend is not supported by the selected model. ACE-Step 'complete' tasks "
            "need a base checkpoint; try a new generation instead."
        )
        detail = client.get(f"/api/songs/{song['id']}").json()
        assert len(detail["versions"]) == 1


def test_cover_reference_rules_and_success(client):
    song, done, assets = completed_song(client)
    reference = assets[0]
    url = f"/api/songs/{song['id']}/cover"
    assert client.post(url, json={"reference_asset_id": "missing"}).status_code == 404
    export = client.post(
        "/api/exports", json={"asset_id": reference["id"], "format": "wav"}
    ).json()
    assert client.post(url, json={"reference_asset_id": export["export_id"]}).status_code == 422
    assert (
        client.post(
            url,
            json={"reference_asset_id": reference["id"], "cover_strength": 1.5},
        ).status_code
        == 422
    )
    response = client.post(
        url,
        json={
            "reference_asset_id": reference["id"],
            "prompt": "jazz trio arrangement",
            "cover_strength": 0.7,
        },
    )
    assert response.status_code == 201, response.text
    job = response.json()
    assert job["version"] == 2
    request = json.loads(job["input_json"])
    assert request["task"] == "cover"
    assert request["reference_audio_path"] == reference["path"]
    assert request["reference_asset_id"] == reference["id"]
    assert request["audio_cover_strength"] == 0.7
    finished = wait(client, job["id"])
    assert finished["status"] == "succeeded", finished
    detail = client.get(f"/api/songs/{song['id']}").json()
    assert detail["cover_asset_id"] == reference["id"]
    assert len(detail["versions"]) == 2
    output = client.get(f"/api/assets/{asset_id_of(client, finished)}/file").content
    assert output != Path(reference["path"]).read_bytes()


def test_failed_cover_does_not_claim_cover_asset_id(client, monkeypatch):
    song, done, assets = completed_song(client)
    reference = assets[0]
    url = f"/api/songs/{song['id']}/cover"
    original_generate = MockBackend.generate

    async def failing_cover(self, request, on_progress):
        if request.task == "cover":
            raise RuntimeError(
                "ACE-Step rejected the request at http://127.0.0.1:8001/release_task "
                "(HTTP 400): absolute audio file paths are not allowed"
            )
        return await original_generate(self, request, on_progress)

    monkeypatch.setattr(MockBackend, "generate", failing_cover)
    response = client.post(url, json={"reference_asset_id": reference["id"]})
    assert response.status_code == 201, response.text
    failed = wait(client, response.json()["id"])
    assert failed["status"] == "failed", failed
    assert "absolute audio file paths are not allowed" in failed["error"]
    detail = client.get(f"/api/songs/{song['id']}").json()
    assert detail["cover_asset_id"] is None

    monkeypatch.setattr(MockBackend, "generate", original_generate)
    response = client.post(url, json={"reference_asset_id": reference["id"]})
    assert response.status_code == 201, response.text
    finished = wait(client, response.json()["id"])
    assert finished["status"] == "succeeded", finished
    detail = client.get(f"/api/songs/{song['id']}").json()
    assert detail["cover_asset_id"] == reference["id"]


def test_patch_generation_label_and_favorite(client):
    _, job = create(client)
    url = f"/api/generations/{job['id']}"
    patched = client.patch(url, json={"label": "Chorus take", "favorite": True})
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["label"] == "Chorus take" and body["favorite"] is True
    cleared = client.patch(url, json={"label": None})
    assert cleared.status_code == 200
    assert cleared.json()["label"] is None and cleared.json()["favorite"] is True
    assert client.patch(url, json={"label": "x" * 200}).status_code == 200
    assert client.patch(url, json={"label": "x" * 201}).status_code == 422
    assert client.patch(url, json={"favorite": "sometimes"}).status_code == 422
    assert client.patch(url, json={"label": 5}).status_code == 422
    assert client.patch(url, json={"favorite": None}).status_code == 422
    assert client.patch(url, json={"nope": 1}).status_code == 422
    assert client.patch("/api/generations/missing", json={"favorite": True}).status_code == 404
    client.post(f"{url}/cancel")


def test_delete_generation_cancels_running_and_removes_assets(client):
    song, done, assets = completed_song(client)
    keep = assets[0]
    keep_path = Path(keep["path"])
    assert keep_path.is_file()
    version = client.post(
        f"/api/songs/{song['id']}/versions", json={"params": {"duration_s": DURATION}}
    ).json()
    response = client.delete(f"/api/generations/{version['id']}")
    assert response.status_code == 200
    assert response.json() == {"deleted": True}
    assert client.get(f"/api/generations/{version['id']}").status_code == 404
    detail = client.get(f"/api/songs/{song['id']}").json()
    assert [item["id"] for item in detail["versions"]] == [done["id"]]
    assert [asset["id"] for asset in detail["assets"]] == [keep["id"]]
    assert keep_path.is_file()
    assert client.get(f"/api/assets/{keep['id']}").status_code == 200
    assert sorted(path.name for path in Path(keep_path).parent.parent.rglob("*.wav")) == [
        keep_path.name
    ]
    assert client.delete(f"/api/generations/{done['id']}").json() == {"deleted": True}
    assert not keep_path.exists()
    assert client.get(f"/api/assets/{keep['id']}").status_code == 404
    assert client.get(f"/api/songs/{song['id']}").json()["versions"] == []
    assert client.delete("/api/generations/missing").status_code == 404


def test_new_mutations_reject_cross_origin(client):
    song, job = create(client)
    headers = {"Origin": "http://evil.example"}
    assert (
        client.post(
            f"/api/songs/{song['id']}/repaint",
            json={"start_s": 0.0, "end_s": 1.0},
            headers=headers,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/songs/{song['id']}/extend", json={"extra_s": 1}, headers=headers
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/songs/{song['id']}/cover",
            json={"reference_asset_id": "x"},
            headers=headers,
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/generations/{job['id']}", json={"favorite": True}, headers=headers
        ).status_code
        == 403
    )
    assert (
        client.delete(f"/api/generations/{job['id']}", headers=headers).status_code == 403
    )
    client.post(f"/api/generations/{job['id']}/cancel")


@pytest.mark.parametrize("endpoint", ["repaint", "extend", "cover"])
def test_edit_endpoints_license_gate_blocks_noncommercial_song(client, endpoint):
    project = client.post("/api/projects", json={"name": "Gate"}).json()
    pid = project["id"]
    allowed = {
        "commercial_mode": False,
        "allow_noncommercial": True,
        "enable_restricted_models": True,
    }
    assert client.patch(f"/api/projects/{pid}", json={"settings": allowed}).status_code == 200
    response = client.post(
        "/api/songs",
        json={
            "project_id": pid,
            "prompt": "gated",
            "model_id": "yue2-3b",
            "params": {"duration_s": 1},
        },
    )
    assert response.status_code == 201, response.text
    song, job = response.json()["song"], response.json()["generation"]
    done = wait(client, job["id"])
    assert done["status"] == "succeeded", done
    asset_id = asset_id_of(client, done)
    # Keep the Tier B opt-in so the noncommercial rule, not the tier check,
    # is what blocks; these are the default commercial settings.
    assert (
        client.patch(
            f"/api/projects/{pid}",
            json={"settings": {"commercial_mode": True, "allow_noncommercial": False}},
        ).status_code
        == 200
    )
    bodies = {
        "repaint": {"start_s": 0.0, "end_s": 1.0},
        "extend": {"extra_s": 1},
        "cover": {"reference_asset_id": asset_id},
    }
    response = client.post(f"/api/songs/{song['id']}/{endpoint}", json=bodies[endpoint])
    assert response.status_code == 403, response.text
    assert response.json()["error"]["message"] == "Model is restricted to noncommercial use"
    assert len(client.get(f"/api/songs/{song['id']}").json()["versions"]) == 1


def test_health_capabilities_mock(client):
    capabilities = client.get("/api/health").json()["backends"]["music_capabilities"]
    assert capabilities == {
        "repaint": True,
        "cover": True,
        "extend": True,
        "max_variants": 8,
    }


def test_health_capabilities_acestep(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("ACESTEP_API_URL", "http://127.0.0.1:1")
    with TestClient(app) as client:
        backends = client.get("/api/health").json()["backends"]
        assert backends["music"] == "acestep"
        assert backends["music_capabilities"] == {
            "repaint": True,
            "cover": True,
            "extend": False,
            "max_variants": 8,
        }


LEGACY_SCHEMA = """
CREATE TABLE generation (
    id VARCHAR NOT NULL,
    song_id VARCHAR NOT NULL,
    version INTEGER NOT NULL,
    status VARCHAR NOT NULL,
    progress INTEGER NOT NULL,
    stage VARCHAR NOT NULL,
    input_json VARCHAR NOT NULL,
    output_json VARCHAR,
    error VARCHAR,
    seed INTEGER,
    created_at DATETIME NOT NULL,
    started_at DATETIME,
    completed_at DATETIME,
    cancel_requested BOOLEAN NOT NULL,
    PRIMARY KEY (id)
);
CREATE INDEX ix_generation_song_id ON generation (song_id);
"""


def test_legacy_database_migrates_without_losing_rows(tmp_path, monkeypatch):
    db_path = tmp_path / "db.sqlite"
    connection = sqlite3.connect(db_path)
    connection.executescript(LEGACY_SCHEMA)
    connection.execute(
        "INSERT INTO generation (id, song_id, version, status, progress, stage, "
        "input_json, output_json, error, seed, created_at, started_at, completed_at, "
        "cancel_requested) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "legacy-generation",
            "legacy-song",
            1,
            "succeeded",
            100,
            "done",
            '{"prompt": "old", "duration_s": 1}',
            '{"asset_id": "gone"}',
            None,
            7,
            "2026-01-01 00:00:00.000000",
            "2026-01-01 00:00:00.000000",
            "2026-01-01 00:00:01.000000",
            0,
        ),
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(app) as client:
        legacy = client.get("/api/generations/legacy-generation")
        assert legacy.status_code == 200, legacy.text
        body = legacy.json()
        assert body["seed"] == 7
        assert body["label"] is None
        assert body["favorite"] is False
        song, job = create(client, params={"duration_s": 1})
        assert wait(client, job["id"])["status"] == "succeeded"
        patched = client.patch(
            f"/api/generations/{job['id']}", json={"label": "new", "favorite": True}
        )
        assert patched.status_code == 200 and patched.json()["label"] == "new"
        assert len(client.get(f"/api/songs/{song['id']}").json()["versions"]) == 1
    connection = sqlite3.connect(db_path)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(generation)")}
    assert {"label", "favorite"} <= columns
    row = connection.execute(
        "SELECT label, favorite FROM generation WHERE id = ?", ("legacy-generation",)
    ).fetchone()
    connection.close()
    assert row == (None, 0)
