"""Phase 3 acceptance: FFmpeg-gated exports, NOTICE sidecars, and library queries."""

import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from phase3_helpers import FakeStemBackend, install_ffmpeg_shim, seed_song

from openmusic import main


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.delenv("OPENMUSIC_FFMPEG_PATH", raising=False)
    monkeypatch.delenv("OPENMUSIC_DEMUCS_PATH", raising=False)
    with TestClient(main.app) as client:
        yield client


def seed(client, title="Export me"):
    project = client.post("/api/projects", json={"name": "Exports"}).json()
    seed_data = seed_song(project["id"], title=title, prompt="seed prompt")
    return project, seed_data


def notice_beside(client, export_id):
    asset = client.get(f"/api/assets/{export_id}").json()
    notice = Path(asset["path"]).with_name("NOTICE.txt")
    assert notice.is_file()
    return asset, notice.read_text(encoding="utf-8")


def test_wav_export_copies_bytes_and_writes_notice(client):
    project, seed_data = seed(client)
    source = Path(seed_data["path"]).read_bytes()
    response = client.post(
        "/api/exports", json={"asset_id": seed_data["asset_id"], "format": "wav"}
    )
    assert response.status_code == 200, response.text
    export_id = response.json()["export_id"]
    assert response.json()["status"] == "succeeded"

    file_response = client.get(f"/api/exports/{export_id}/file")
    assert file_response.status_code == 200
    assert file_response.content == source
    assert file_response.headers["content-type"].startswith("audio/wav")

    asset, notice = notice_beside(client, export_id)
    assert asset["kind"] == "export"
    assert asset["mime"] == "audio/wav"
    assert asset["duration_s"] == 0.5
    assert "OpenMusic Studio" in notice
    assert "ACE-Step 1.5" in notice
    assert "MIT" in notice
    assert "https://github.com/ace-step/ACE-Step-1.5" in notice
    assert "Demucs" not in notice

    sidecar = Path(asset["path"]).with_suffix(".json")
    assert sidecar.is_file()
    provenance = json.loads(sidecar.read_text(encoding="utf-8"))
    assert provenance["app"] == "OpenMusic Studio"
    assert provenance["model"] == "ace-step-1.5"
    assert provenance["seed"] == 7
    assert provenance["ai_generated"] is True
    assert project["id"]


def test_mp3_and_flac_exports_use_the_ffmpeg_shim(client, tmp_path, monkeypatch):
    log = install_ffmpeg_shim(tmp_path, monkeypatch)
    _, seed_data = seed(client)
    source = Path(seed_data["path"]).read_bytes()

    mp3 = client.post(
        "/api/exports", json={"asset_id": seed_data["asset_id"], "format": "mp3"}
    )
    assert mp3.status_code == 200, mp3.text
    mp3_id = mp3.json()["export_id"]
    mp3_file = client.get(f"/api/exports/{mp3_id}/file")
    assert mp3_file.status_code == 200
    assert mp3_file.content == b"SHIM:" + source
    assert mp3_file.headers["content-type"].startswith("audio/mpeg")
    mp3_asset, mp3_notice = notice_beside(client, mp3_id)
    assert mp3_asset["mime"] == "audio/mpeg"
    assert Path(mp3_asset["path"]).suffix == ".mp3"
    assert "ACE-Step 1.5" in mp3_notice

    flac = client.post(
        "/api/exports", json={"asset_id": seed_data["asset_id"], "format": "flac"}
    )
    assert flac.status_code == 200, flac.text
    flac_id = flac.json()["export_id"]
    flac_file = client.get(f"/api/exports/{flac_id}/file")
    assert flac_file.content == b"SHIM:" + source
    assert flac_file.headers["content-type"].startswith("audio/flac")
    flac_asset, _ = notice_beside(client, flac_id)
    assert flac_asset["mime"] == "audio/flac"
    assert Path(flac_asset["path"]).suffix == ".flac"

    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert "-codec:a libmp3lame" in lines[0]
    assert "-codec:a flac" in lines[1]
    assert seed_data["path"] in lines[0]
    assert str(Path(flac_asset["path"])) in lines[1]
    assert Path(mp3_asset["path"]).parent != Path(flac_asset["path"]).parent


def test_missing_ffmpeg_blocks_mp3_but_wav_still_works(client, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_FFMPEG_PATH", str(tmp_path / "missing-ffmpeg"))
    _, seed_data = seed(client)

    system = client.get("/api/system").json()
    assert system["ffmpeg"] == {"found": False, "path": None}

    for fmt in ("mp3", "flac"):
        response = client.post(
            "/api/exports", json={"asset_id": seed_data["asset_id"], "format": fmt}
        )
        assert response.status_code == 409, response.text
        assert response.json()["error"]["message"] == main.FFMPEG_MISSING_MESSAGE
    with main.Session(main.app.state.engine) as session:
        assert session.exec(main.select(main.Asset).where(main.Asset.kind == "export")).all() == []

    wav = client.post(
        "/api/exports", json={"asset_id": seed_data["asset_id"], "format": "wav"}
    )
    assert wav.status_code == 200
    assert client.get(f"/api/exports/{wav.json()['export_id']}/file").content == Path(
        seed_data["path"]
    ).read_bytes()


def test_ffmpeg_failure_is_reported_and_cleaned_up(client, tmp_path, monkeypatch):
    shim = tmp_path / "broken"
    shim.mkdir()
    batch = shim / "ffmpeg.bat"
    batch.write_text("@echo off\r\necho boom 1>&2\r\nexit /b 3\r\n", encoding="ascii")
    monkeypatch.setenv("OPENMUSIC_FFMPEG_PATH", str(batch))
    _, seed_data = seed(client)

    response = client.post(
        "/api/exports", json={"asset_id": seed_data["asset_id"], "format": "mp3"}
    )
    assert response.status_code == 500, response.text
    message = response.json()["error"]["message"]
    assert "exit 3" in message and "boom" in message
    assert not list(tmp_path.rglob("*.mp3"))


def test_stem_export_notice_includes_demucs(client, tmp_path, monkeypatch):
    project = client.post("/api/projects", json={"name": "Stems export"}).json()
    client.patch(
        f"/api/projects/{project['id']}",
        json={
            "settings": {
                "enable_restricted_models": True,
                "commercial_mode": False,
                "allow_noncommercial": True,
            }
        },
    )
    seed_data = seed_song(project["id"], title="Stem source")
    monkeypatch.setattr(main, "make_stem_backend", lambda: FakeStemBackend())
    job = client.post("/api/stems", json={"asset_id": seed_data["asset_id"]}).json()
    for _ in range(100):
        finished = client.get(f"/api/stems/{job['job_id']}").json()
        if finished["status"] in {"succeeded", "failed"}:
            break
        time.sleep(0.02)
    assert finished["status"] == "succeeded", finished
    stem = finished["stems"][0]
    assert stem["name"] == "vocals"

    export = client.post("/api/exports", json={"asset_id": stem["asset_id"], "format": "wav"})
    assert export.status_code == 200, export.text
    asset, notice = notice_beside(client, export.json()["export_id"])
    assert "ACE-Step 1.5" in notice
    assert "Demucs (htdemucs)" in notice
    assert "research-only" in notice
    assert "https://github.com/adefossez/demucs" in notice
    assert Path(asset["path"]).name == f"{export.json()['export_id']}.wav"


def test_library_filters_and_search(client):
    project = client.post("/api/projects", json={"name": "Library"}).json()
    other = client.post("/api/projects", json={"name": "Other"}).json()
    songs = {
        "a": seed_song(
            project["id"],
            title="Midnight Drive",
            prompt="synthwave night",
            created_at=datetime(2026, 1, 5, tzinfo=UTC),
        ),
        "b": seed_song(
            project["id"],
            title="Sunrise Guitar",
            prompt="acoustic morning",
            model_id="ace-step-1.5-xl",
            instrumental=True,
            favorite=True,
            created_at=datetime(2026, 2, 10, tzinfo=UTC),
        ),
        "c": seed_song(
            project["id"],
            title="Deep Bass",
            prompt="808 instrumental",
            model_id="heartmula-3b",
            instrumental=True,
            created_at=datetime(2026, 3, 15, tzinfo=UTC),
        ),
        "d": seed_song(
            project["id"],
            title="Skyline",
            prompt="drive at midnight",
            created_at=datetime(2026, 4, 20, tzinfo=UTC),
        ),
        "e": seed_song(
            project["id"],
            title="Quiet Piano",
            prompt="soft keys",
            model_id="heartmula-3b",
            favorite=True,
            created_at=datetime(2026, 5, 25, tzinfo=UTC),
        ),
    }
    seed_song(other["id"], title="Midnight Drive", prompt="elsewhere")
    with main.Session(main.app.state.engine) as session:
        second_take = main.Generation(
            song_id=songs["d"]["song_id"],
            version=2,
            status="succeeded",
            input_json="{}",
            favorite=True,
        )
        session.add(second_take)
        session.commit()

    def ids(**params):
        response = client.get("/api/songs", params={"project_id": project["id"], **params})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == len(body["items"])
        return [item["id"] for item in body["items"]]

    assert ids() == [songs[key]["song_id"] for key in "abcde"]
    assert ids(model="ace-step-1.5") == [songs["a"]["song_id"], songs["d"]["song_id"]]
    assert ids(instrumental=True) == [songs["b"]["song_id"], songs["c"]["song_id"]]
    assert ids(instrumental=False) == [
        songs["a"]["song_id"],
        songs["d"]["song_id"],
        songs["e"]["song_id"],
    ]
    assert ids(favorite=True) == [
        songs["b"]["song_id"],
        songs["d"]["song_id"],
        songs["e"]["song_id"],
    ]
    assert ids(favorite=False) == [songs["a"]["song_id"], songs["c"]["song_id"]]
    assert ids(q="midnight") == [songs["a"]["song_id"], songs["d"]["song_id"]]
    assert ids(q="GUITAR") == [songs["b"]["song_id"]]
    assert ids(q="DRIVE at") == [songs["d"]["song_id"]]
    assert ids(since="2026-03-01") == [
        songs["c"]["song_id"],
        songs["d"]["song_id"],
        songs["e"]["song_id"],
    ]
    assert ids(until="2026-02-28") == [songs["a"]["song_id"], songs["b"]["song_id"]]
    assert ids(since="2026-02-01", until="2026-03-31") == [
        songs["b"]["song_id"],
        songs["c"]["song_id"],
    ]
    assert ids(since="2026-04-20T00:00:00Z") == [
        songs["d"]["song_id"],
        songs["e"]["song_id"],
    ]
    assert ids(model="heartmula-3b", instrumental=True) == [songs["c"]["song_id"]]
    assert ids(q="midnight", favorite=False) == [songs["a"]["song_id"]]

    assert (
        client.get(
            "/api/songs", params={"project_id": project["id"], "since": "yesterday"}
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/api/songs", params={"project_id": project["id"], "until": "13/01/2026"}
        ).status_code
        == 422
    )
    assert client.get("/api/songs").status_code == 422
    assert client.get("/api/songs", params={"project_id": "missing"}).status_code == 404


def test_export_delete_removes_notice_when_folder_empty(client):
    _, seed_data = seed(client)
    export = client.post(
        "/api/exports", json={"asset_id": seed_data["asset_id"], "format": "wav"}
    ).json()
    export_id = export["export_id"]
    asset = client.get(f"/api/assets/{export_id}").json()
    folder = Path(asset["path"]).parent
    assert (folder / "NOTICE.txt").is_file()
    with main.Session(main.app.state.engine) as session:
        row = session.get(main.Asset, export_id)
        assert row is not None
        main.remove_asset_file(row)
        session.delete(row)
        session.commit()
    assert not folder.exists()
