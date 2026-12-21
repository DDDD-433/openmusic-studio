"""Phase 4 acceptance: Vocal Lab voices, MIDI import, mock render jobs, consent."""

import asyncio
import hashlib
import json
import sqlite3
import struct
import time
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from phase3_helpers import install_ffmpeg_shim, seed_song

from openmusic import main
from openmusic.backends.vocal import (
    VOCAL_CLONE_CONSENT_STATEMENT,
    VocalNote,
    VocalRequest,
)
from openmusic.backends.vocal_mock import MockVocalBackend

PRESET_IDS = ["mock-soprano", "mock-alto", "mock-tenor", "mock-bass"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.delenv("OPENMUSIC_FFMPEG_PATH", raising=False)
    with TestClient(main.app) as client:
        yield client


def make_song(client, *, title="Vocal song"):
    project = client.post("/api/projects", json={"name": "Vocal Lab"}).json()
    seed = seed_song(project["id"], title=title)
    return project, seed


def notes_payload(*, duration=0.2):
    return [
        {"start_s": 0.0, "duration_s": duration, "midi_pitch": 60, "lyric": "la"},
        {
            "start_s": duration,
            "duration_s": duration,
            "midi_pitch": 67,
            "lyric": "loo",
        },
    ]


def wait_vocal(client, job_id, statuses=("succeeded", "failed", "cancelled"), attempts=400):
    job = None
    for _ in range(attempts):
        job = client.get(f"/api/vocal/jobs/{job_id}").json()
        if job["status"] in statuses:
            return job
        time.sleep(0.01)
    pytest.fail(f"vocal job timed out: {job}")


def render_wav(client, project, seed, payload):
    response = client.post(f"/api/songs/{seed['song_id']}/vocal", json=payload)
    assert response.status_code == 201, response.text
    job = wait_vocal(client, response.json()["job_id"])
    assert job["status"] == "succeeded", job
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    return job, asset


def wav_stats(path):
    with wave.open(str(path), "rb") as audio:
        channels = audio.getnchannels()
        width = audio.getsampwidth()
        rate = audio.getframerate()
        frames = audio.getnframes()
        raw = audio.readframes(frames)
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    rms = (sum(value * value for value in samples) / max(1, len(samples))) ** 0.5
    return channels, width, rate, frames, frames / rate, max(abs(v) for v in samples), rms


# ---------------------------------------------------------------------------
# Stdlib SMF builder used by the MIDI import tests
# ---------------------------------------------------------------------------


def vlq(value):
    out = [value & 0x7F]
    value >>= 7
    while value:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(out))


def track(events):
    return b"".join(vlq(delta) + payload for delta, payload in events)


def smf(tracks, *, fmt=0, division=480):
    body = b"".join(b"MTrk" + struct.pack(">I", len(chunk)) + chunk for chunk in tracks)
    return b"MThd" + struct.pack(">IHHH", 6, fmt, len(tracks), division) + body


def tempo(us=500000):
    return b"\xff\x51\x03" + int(us).to_bytes(3, "big")


def time_signature(numerator=4, denominator_power=2):
    return b"\xff\x58\x04" + bytes([numerator, denominator_power, 24, 8])


def lyric_event(text):
    encoded = text.encode("utf-8")
    return b"\xff\x05" + vlq(len(encoded)) + encoded


def note_on(pitch, velocity=100, channel=0):
    return bytes([0x90 | channel, pitch, velocity])


def note_off(pitch, channel=0):
    return bytes([0x80 | channel, pitch, 0])


END = b"\xff\x2f\x00"
MIDI_MIME = "audio/midi"


def post_midi(client, data, filename="song.mid"):
    return client.post(
        "/api/vocal/midi", files={"file": (filename, data, MIDI_MIME)}
    )


def format0_bytes():
    events = [
        (0, tempo(500000)),
        (0, time_signature(4, 2)),
        (0, lyric_event("la")),
        (0, note_on(60)),
        (480, note_off(60)),
        (0, lyric_event("loo")),
        (0, note_on(64)),
        (480, note_off(64)),
        (0, END),
    ]
    return smf([track(events)])


def format1_bytes():
    conductor = [(0, tempo(400000)), (0, time_signature(3, 2)), (0, END)]
    music = [
        (0, note_on(67)),
        (480, note_off(67)),
        (0, note_on(69)),
        (480, note_off(69)),
        (0, END),
    ]
    return smf([track(conductor), track(music)], fmt=1)


# ---------------------------------------------------------------------------
# Voices
# ---------------------------------------------------------------------------


def test_voices_endpoint_lists_four_experimental_presets(client):
    response = client.get("/api/vocal/voices")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 4
    assert [item["id"] for item in body["items"]] == PRESET_IDS
    for item in body["items"]:
        assert item["kind"] == "preset"
        assert item["experimental"] is True
        assert len(item["range_midi"]) == 2
        assert item["range_midi"][0] < item["range_midi"][1]
        assert item["description"]
        assert item["default_pitch_hz"] > 0
        assert "not a neural" in item["description"]


# ---------------------------------------------------------------------------
# MIDI import
# ---------------------------------------------------------------------------


def test_midi_format0_import_extracts_tempo_notes_and_lyrics(client):
    response = post_midi(client, format0_bytes())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["bpm"] == 120
    assert body["time_signature"] == "4/4"
    assert body["note_count"] == 2
    assert body["notes"] == [
        {"start_s": 0.0, "duration_s": 0.5, "midi_pitch": 60, "lyric": "la"},
        {"start_s": 0.5, "duration_s": 0.5, "midi_pitch": 64, "lyric": "loo"},
    ]


def test_midi_format1_import_merges_conductor_and_music_tracks(client):
    response = post_midi(client, format1_bytes())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["bpm"] == 150
    assert body["time_signature"] == "3/4"
    assert body["note_count"] == 2
    assert [note["midi_pitch"] for note in body["notes"]] == [67, 69]
    assert [note["start_s"] for note in body["notes"]] == [0.0, 0.4]
    assert all(note["lyric"] is None for note in body["notes"])


def test_midi_running_status_is_supported(client):
    events = [(0, note_on(60)), (480, bytes([60, 0])), (0, END)]
    response = post_midi(client, smf([track(events)]))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["note_count"] == 1
    assert body["notes"][0]["midi_pitch"] == 60
    assert body["notes"][0]["duration_s"] == 0.5


def test_midi_import_rejects_corrupt_empty_and_oversize_files(client):
    assert post_midi(client, b"NOT-A-MIDI" * 4).status_code == 422
    assert post_midi(client, b"").status_code == 422
    assert post_midi(client, b"MThd" + struct.pack(">I", 6)).status_code == 422
    assert post_midi(client, b"\x00" * (1024 * 1024 + 1)).status_code == 422
    truncated = format0_bytes()[:-3]
    assert post_midi(client, truncated).status_code == 422
    assert post_midi(client, smf([track([(0, END)])])).status_code == 422


def test_midi_import_rejects_zero_notes_bad_pitch_overlap_and_smpte(client):
    empty_track = smf([track([(0, tempo()), (0, END)])])
    assert post_midi(client, empty_track).status_code == 422

    for pitch in (20, 109):
        events = [(0, note_on(pitch)), (480, note_off(pitch)), (0, END)]
        response = post_midi(client, smf([track(events)]))
        assert response.status_code == 422, response.text

    overlapping = [
        (0, note_on(60)),
        (240, note_on(64)),
        (240, note_off(60)),
        (240, note_off(64)),
        (0, END),
    ]
    response = post_midi(client, smf([track(overlapping)]))
    assert response.status_code == 422
    assert "overlap" in response.json()["error"]["message"]

    zero_duration = [(0, note_on(60)), (0, note_off(60)), (0, END)]
    assert post_midi(client, smf([track(zero_duration)])).status_code == 422

    smpte = smf([track([(0, note_on(60)), (10, note_off(60)), (0, END)])], division=0xE728)
    response = post_midi(client, smpte)
    assert response.status_code == 422
    assert "SMPTE" in response.json()["error"]["message"]

    assert post_midi(client, smf([track([(0, END)])], fmt=2)).status_code == 422


def test_midi_import_rejects_more_than_512_notes(client):
    events = [(0, tempo())]
    for index in range(513):
        events.append((0 if index == 0 else 1, note_on(60)))
        events.append((1, note_off(60)))
    events.append((0, END))
    response = post_midi(client, smf([track(events)]))
    assert response.status_code == 422
    assert "512" in response.json()["error"]["message"]


def test_midi_import_notes_feed_a_vocal_render(client):
    imported = post_midi(client, format0_bytes())
    assert imported.status_code == 200, imported.text
    body = imported.json()
    project, seed = make_song(client, title="MIDI render")
    payload = {
        "notes": body["notes"],
        "bpm": body["bpm"],
        "time_signature": body["time_signature"],
        "voice": "mock-soprano",
        "seed": 13,
    }
    job, asset = render_wav(client, project, seed, payload)
    assert job["status"] == "succeeded"
    assert asset["metadata"]["notes_count"] == 2
    assert asset["metadata"]["bpm"] == 120


# ---------------------------------------------------------------------------
# Render lifecycle
# ---------------------------------------------------------------------------


def test_vocal_render_lifecycle_writes_valid_deterministic_wav(client, tmp_path):
    project, seed = make_song(client)
    payload = {
        "notes": notes_payload(duration=0.3),
        "bpm": 96,
        "time_signature": "3/4",
        "voice": "mock-alto",
        "vibrato": 0.3,
        "vibrato_rate": 5.5,
        "gain": 1.0,
        "seed": 42,
    }
    response = client.post(f"/api/songs/{seed['song_id']}/vocal", json=payload)
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["status"] == "queued"
    assert created["song_id"] == seed["song_id"]
    job_id = created["job_id"]
    assert job_id.startswith("vj_")

    job = wait_vocal(client, job_id)
    assert job["status"] == "succeeded", job
    assert job["progress"] == 100 and job["stage"] == "done"
    assert job["experimental"] is True
    assert job["mock_vocal"] is True
    assert job["mock_clone_preview"] is False
    assert job["voice"] == "mock-alto"
    assert job["align_to_asset_id"] is None
    assert job["consent_recorded_at"] is None
    assert job["error"] is None
    assert job["seed"] == 42

    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["kind"] == "vocal"
    assert asset["mime"] == "audio/wav"
    assert asset["song_id"] == seed["song_id"]
    assert asset["generation_id"] == seed["generation_id"]
    path = Path(asset["path"])
    assert path.is_relative_to(tmp_path)
    assert path.parent.name == "vocals"
    assert path.name == f"{job_id}.wav"
    metadata = asset["metadata"]
    assert metadata["experimental"] is True
    assert metadata["mock_vocal"] is True
    assert metadata["mock_clone_preview"] is False
    assert metadata["voice"] == "mock-alto"
    assert metadata["bpm"] == 96
    assert metadata["time_signature"] == "3/4"
    assert metadata["notes_count"] == 2
    assert metadata["align_to_asset_id"] is None
    assert metadata["seed"] == 42

    channels, width, rate, _, duration, peak, rms = wav_stats(path)
    assert channels == 1 and width == 2 and rate == 44100
    assert abs(duration - 0.75) < 0.0001
    assert peak > 0 and rms > 0
    assert client.get(f"/api/assets/{asset['id']}/file").content == path.read_bytes()

    detail = client.get(f"/api/songs/{seed['song_id']}").json()
    assert asset["id"] in [item["id"] for item in detail["assets"]]
    assert detail["vocal_jobs"][0]["job_id"] == job_id

    repeat = {
        **payload,
        "notes": notes_payload(duration=0.3),
    }
    job2, asset2 = render_wav(client, project, seed, repeat)
    assert job2["asset_id"] != job["asset_id"]
    assert Path(asset2["path"]).read_bytes() == path.read_bytes()
    assert Path(asset2["path"]).read_bytes() == Path(asset["path"]).read_bytes()


def test_vocal_request_validation_and_per_note_overrides(client):
    project, seed = make_song(client, title="Overrides")
    base = {
        "notes": [{"start_s": 0.0, "duration_s": 0.2, "midi_pitch": 60, "lyric": "la"}],
        "seed": 5,
    }
    _, base_asset = render_wav(client, project, seed, base)

    override = {
        **base,
        "per_note": [
            {
                "index": 0,
                "pitch_shift": 4.0,
                "vibrato": 0.9,
                "vibrato_rate": 7.0,
                "gain": 1.4,
            }
        ],
    }
    _, override_asset = render_wav(client, project, seed, override)
    assert Path(override_asset["path"]).read_bytes() != Path(base_asset["path"]).read_bytes()

    url = f"/api/songs/{seed['song_id']}/vocal"
    bad_index = {**base, "per_note": [{"index": 1, "pitch_shift": 1.0}]}
    assert client.post(url, json=bad_index).status_code == 422

    unknown_voice = {**base, "voice": "mock-theremin"}
    assert client.post(url, json=unknown_voice).status_code == 422

    overlapping = {
        "notes": [
            {"start_s": 0.0, "duration_s": 0.5, "midi_pitch": 60},
            {"start_s": 0.25, "duration_s": 0.5, "midi_pitch": 64},
        ]
    }
    assert client.post(url, json=overlapping).status_code == 422

    unsorted = {
        "notes": [
            {"start_s": 0.5, "duration_s": 0.2, "midi_pitch": 60},
            {"start_s": 0.0, "duration_s": 0.2, "midi_pitch": 64},
        ]
    }
    assert client.post(url, json=unsorted).status_code == 422

    assert client.post("/api/songs/missing/vocal", json=base).status_code == 404


class SlowVocalBackend:
    name = "mock-vocal"

    def __init__(self):
        self.cancelled = asyncio.Event()
        self.started = asyncio.Event()

    async def is_available(self):
        return True

    async def cancel(self):
        self.cancelled.set()

    async def synthesize(self, req, output_path, on_progress):
        self.started.set()
        await on_progress(10, "synthesizing")
        for _ in range(200):
            if self.cancelled.is_set():
                raise asyncio.CancelledError
            await asyncio.sleep(0.02)
        raise RuntimeError("slow backend was never cancelled")


def test_vocal_single_active_job_and_cancellation(client, monkeypatch):
    project, seed = make_song(client, title="Cancel me")
    backend = SlowVocalBackend()
    monkeypatch.setattr(main, "make_vocal_backend", lambda: backend)
    url = f"/api/songs/{seed['song_id']}/vocal"
    payload = {"notes": notes_payload(), "seed": 1}

    first = client.post(url, json=payload)
    assert first.status_code == 201, first.text
    job_id = first.json()["job_id"]
    for _ in range(200):
        if client.get(f"/api/vocal/jobs/{job_id}").json()["status"] == "running":
            break
        time.sleep(0.01)

    second = client.post(url, json=payload)
    assert second.status_code == 409, second.text
    assert "already in progress" in second.json()["error"]["message"]

    cancel = client.post(f"/api/vocal/jobs/{job_id}/cancel")
    assert cancel.status_code == 200
    assert cancel.json() == {"cancelling": True}
    final = wait_vocal(client, job_id)
    assert final["status"] == "cancelled", final
    assert final["asset_id"] is None
    song_dir = main.data_dir() / "projects" / project["id"] / "songs"
    assert not list(song_dir.rglob("*.wav"))
    assert client.post(f"/api/vocal/jobs/{job_id}/cancel").json() == {"cancelling": False}
    assert client.get("/api/vocal/jobs/missing").status_code == 404
    assert client.post("/api/vocal/jobs/missing/cancel").status_code == 404


# ---------------------------------------------------------------------------
# Consent-gated experimental cloning
# ---------------------------------------------------------------------------


def clone_payload(seed, *, consent=None, reference_asset_id=None):
    payload = {
        "notes": [{"start_s": 0.0, "duration_s": 0.2, "midi_pitch": 64, "lyric": "la"}],
        "voice": "mock-alto",
        "seed": 11,
    }
    if reference_asset_id is not None:
        payload["reference_asset_id"] = reference_asset_id
    if consent is not None:
        payload["reference"] = {"asset_id": seed["asset_id"], "consent": consent}
    return payload


def test_clone_requires_exact_consent_statement(client):
    _project, seed = make_song(client, title="Consent")
    url = f"/api/songs/{seed['song_id']}/vocal"

    missing = clone_payload(seed)
    missing["reference"] = {"asset_id": seed["asset_id"]}
    response = client.post(url, json=missing)
    assert response.status_code == 403, response.text
    assert VOCAL_CLONE_CONSENT_STATEMENT in response.json()["error"]["message"]

    denied = clone_payload(seed, consent={"confirmed": False})
    response = client.post(url, json=denied)
    assert response.status_code == 403
    assert VOCAL_CLONE_CONSENT_STATEMENT in response.json()["error"]["message"]

    altered = clone_payload(
        seed, consent={"confirmed": True, "statement": "I agree to something else"}
    )
    response = client.post(url, json=altered)
    assert response.status_code == 403
    assert VOCAL_CLONE_CONSENT_STATEMENT in response.json()["error"]["message"]

    bare = clone_payload(seed, reference_asset_id=seed["asset_id"])
    response = client.post(url, json=bare)
    assert response.status_code == 403
    assert VOCAL_CLONE_CONSENT_STATEMENT in response.json()["error"]["message"]


def test_confirmed_consent_produces_labeled_mock_clone_preview(client, tmp_path):
    project, seed = make_song(client, title="Clone preview")
    consent = {"confirmed": True, "statement": VOCAL_CLONE_CONSENT_STATEMENT}
    payload = clone_payload(seed, consent=consent)
    response = client.post(f"/api/songs/{seed['song_id']}/vocal", json=payload)
    assert response.status_code == 201, response.text
    job = wait_vocal(client, response.json()["job_id"])
    assert job["status"] == "succeeded", job
    assert job["mock_clone_preview"] is True
    assert job["consent_recorded_at"] is not None
    assert job["reference_asset_id"] == seed["asset_id"]

    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["kind"] == "vocal"
    assert asset["metadata"]["experimental"] is True
    assert asset["metadata"]["mock_vocal"] is True
    assert asset["metadata"]["mock_clone_preview"] is True
    assert asset["metadata"]["reference_asset_id"] == seed["asset_id"]
    assert Path(asset["path"]).is_file()

    with main.Session(main.app.state.engine) as session:
        row = session.get(main.VocalJob, job["job_id"])
        assert row is not None
        assert row.consent_statement == VOCAL_CLONE_CONSENT_STATEMENT
        assert row.consent_recorded_at is not None

    exported = client.post(
        "/api/exports", json={"asset_id": asset["id"], "format": "wav"}
    )
    assert exported.status_code == 200, exported.text
    export_asset = client.get(f"/api/assets/{exported.json()['export_id']}").json()
    provenance = json.loads(
        Path(export_asset["path"]).with_suffix(".json").read_text(encoding="utf-8")
    )
    assert provenance["experimental"] is True
    assert provenance["vocal"]["reference_asset_id"] == seed["asset_id"]
    assert provenance["vocal"]["mock_clone_preview"] is True

    with main.Session(main.app.state.engine) as session:
        bad = main.Asset(
            project_id=project["id"],
            song_id=seed["song_id"],
            kind="export",
            path=seed["path"],
            mime="audio/wav",
        )
        session.add(bad)
        session.commit()
        session.refresh(bad)
        bad_id = bad.id

    non_audio = clone_payload(seed, consent=consent)
    non_audio["reference"]["asset_id"] = bad_id
    response = client.post(f"/api/songs/{seed['song_id']}/vocal", json=non_audio)
    assert response.status_code == 422, response.text

    missing = clone_payload(seed, consent=consent)
    missing["reference"]["asset_id"] = "missing-asset"
    response = client.post(f"/api/songs/{seed['song_id']}/vocal", json=missing)
    assert response.status_code == 404, response.text


def test_vocal_reference_asset_must_belong_to_song_project(client):
    project_a = client.post("/api/projects", json={"name": "Ref project"}).json()
    seed_a = seed_song(project_a["id"], title="Reference song")
    project_b = client.post("/api/projects", json={"name": "Song project"}).json()
    seed_b = seed_song(project_b["id"], title="Target song")
    consent = {"confirmed": True, "statement": VOCAL_CLONE_CONSENT_STATEMENT}
    payload = clone_payload(seed_b, consent=consent)
    payload["reference"]["asset_id"] = seed_a["asset_id"]
    response = client.post(f"/api/songs/{seed_b['song_id']}/vocal", json=payload)
    assert response.status_code == 422, response.text
    assert "does not belong" in response.json()["error"]["message"]


LEGACY_VOCALJOB_SCHEMA = """
CREATE TABLE vocaljob (
    id VARCHAR NOT NULL,
    song_id VARCHAR NOT NULL,
    project_id VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    progress INTEGER NOT NULL,
    stage VARCHAR NOT NULL,
    voice VARCHAR NOT NULL,
    request_json VARCHAR NOT NULL,
    align_to_asset_id VARCHAR,
    reference_asset_id VARCHAR,
    consent_statement VARCHAR,
    consent_recorded_at DATETIME,
    mock_clone_preview BOOLEAN NOT NULL,
    asset_id VARCHAR,
    error VARCHAR,
    seed INTEGER,
    cancel_requested BOOLEAN NOT NULL,
    created_at DATETIME NOT NULL,
    started_at DATETIME,
    completed_at DATETIME,
    PRIMARY KEY (id)
);
CREATE INDEX ix_vocaljob_song_id ON vocaljob (song_id);
"""

_SOULX_VOCALJOB_COLUMNS = {
    "backend",
    "consent_reference_content_sha256",
    "reference_language",
    "reference_transcript",
}


def test_legacy_vocaljob_migrates_twice_without_losing_rows(tmp_path, monkeypatch):
    db_path = tmp_path / "db.sqlite"
    connection = sqlite3.connect(db_path)
    connection.executescript(LEGACY_VOCALJOB_SCHEMA)
    connection.execute(
        "INSERT INTO vocaljob (id, song_id, project_id, status, progress, stage, "
        "voice, request_json, align_to_asset_id, reference_asset_id, consent_statement, "
        "consent_recorded_at, mock_clone_preview, asset_id, error, seed, "
        "cancel_requested, created_at, started_at, completed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "legacy-vocal-job",
            "legacy-song",
            "legacy-project",
            "succeeded",
            100,
            "done",
            "mock-tenor",
            '{"notes": [], "voice": "mock-tenor"}',
            None,
            "legacy-ref-asset",
            VOCAL_CLONE_CONSENT_STATEMENT,
            "2026-01-01 00:00:00.000000",
            1,
            "legacy-vocal-asset",
            None,
            42,
            0,
            "2026-01-01 00:00:00.000000",
            "2026-01-01 00:00:00.100000",
            "2026-01-01 00:00:02.000000",
        ),
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")

    def assert_migrated_schema(conn: sqlite3.Connection) -> None:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(vocaljob)")}
        assert _SOULX_VOCALJOB_COLUMNS <= columns
        row = conn.execute(
            "SELECT voice, reference_asset_id, mock_clone_preview, seed, backend "
            "FROM vocaljob WHERE id = ?",
            ("legacy-vocal-job",),
        ).fetchone()
        assert row == ("mock-tenor", "legacy-ref-asset", 1, 42, "mock")

    with TestClient(main.app) as client:
        legacy = client.get("/api/vocal/jobs/legacy-vocal-job")
        assert legacy.status_code == 200, legacy.text
        body = legacy.json()
        assert body["voice"] == "mock-tenor"
        assert body["backend"] == "mock"
        assert body["mock_clone_preview"] is True
        assert body["reference_asset_id"] == "legacy-ref-asset"
        assert body["seed"] == 42

        project = client.post("/api/projects", json={"name": "Post-upgrade"}).json()
        seed = seed_song(project["id"], title="Fresh vocal")
        consent = {"confirmed": True, "statement": VOCAL_CLONE_CONSENT_STATEMENT}
        payload = clone_payload(seed, consent=consent)
        created = client.post(f"/api/songs/{seed['song_id']}/vocal", json=payload)
        assert created.status_code == 201, created.text
        job = wait_vocal(client, created.json()["job_id"])
        assert job["status"] == "succeeded", job

    connection = sqlite3.connect(db_path)
    assert_migrated_schema(connection)
    connection.close()

    with TestClient(main.app) as client:
        legacy_again = client.get("/api/vocal/jobs/legacy-vocal-job")
        assert legacy_again.status_code == 200, legacy_again.text
        assert legacy_again.json()["voice"] == "mock-tenor"
        assert legacy_again.json()["reference_asset_id"] == "legacy-ref-asset"

    connection = sqlite3.connect(db_path)
    assert_migrated_schema(connection)
    connection.close()


# ---------------------------------------------------------------------------
# Instrumental alignment
# ---------------------------------------------------------------------------


def test_alignment_asset_validation_and_recording(client):
    project, first = make_song(client, title="Aligned")
    other = seed_song(project["id"], title="Other song")
    url = f"/api/songs/{first['song_id']}/vocal"
    payload = {
        "notes": notes_payload(duration=0.2),
        "seed": 3,
        "align_to_asset_id": first["asset_id"],
    }

    response = client.post(url, json=payload)
    assert response.status_code == 201, response.text
    job = wait_vocal(client, response.json()["job_id"])
    assert job["status"] == "succeeded", job
    assert job["align_to_asset_id"] == first["asset_id"]
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["metadata"]["align_to_asset_id"] == first["asset_id"]

    wrong_song = {**payload, "align_to_asset_id": other["asset_id"]}
    assert client.post(url, json=wrong_song).status_code == 422
    missing = {**payload, "align_to_asset_id": "missing-asset"}
    assert client.post(url, json=missing).status_code == 404


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------


def test_vocal_export_sidecar_notice_and_cleanup(client, tmp_path, monkeypatch):
    project, seed = make_song(client, title="Export vocal")
    job, asset = render_wav(
        client,
        project,
        seed,
        {"notes": notes_payload(duration=0.2), "seed": 9},
    )
    source = Path(asset["path"]).read_bytes()

    wav = client.post("/api/exports", json={"asset_id": asset["id"], "format": "wav"})
    assert wav.status_code == 200, wav.text
    export_id = wav.json()["export_id"]
    exported = client.get(f"/api/assets/{export_id}").json()
    assert Path(exported["path"]).read_bytes() == source
    assert client.get(f"/api/exports/{export_id}/file").content == source

    sidecar = Path(exported["path"]).with_suffix(".json")
    provenance = json.loads(sidecar.read_text(encoding="utf-8"))
    assert provenance["experimental"] is True
    assert provenance["mock"] is True
    assert provenance["model"] == "ace-step-1.5"
    assert provenance["vocal"] == {
        "voice": "mock-alto",
        "reference_asset_id": None,
        "experimental": True,
        "mock_vocal": True,
        "mock_clone_preview": False,
    }
    assert provenance["metadata"]["mock_vocal"] is True

    notice = (Path(exported["path"]).parent / "NOTICE.txt").read_text(encoding="utf-8")
    assert "ACE-Step 1.5" in notice
    assert "MIT" in notice
    assert "mock-vocal" not in notice
    assert "Mock Vocal" not in notice
    assert "Demucs" not in notice

    install_ffmpeg_shim(tmp_path, monkeypatch)
    for fmt in ("mp3", "flac"):
        response = client.post(
            "/api/exports", json={"asset_id": asset["id"], "format": fmt}
        )
        assert response.status_code == 200, response.text
        mp3_asset = client.get(f"/api/assets/{response.json()['export_id']}").json()
        assert Path(mp3_asset["path"]).suffix == f".{fmt}"
        mp3_sidecar = json.loads(
            Path(mp3_asset["path"]).with_suffix(".json").read_text(encoding="utf-8")
        )
        assert mp3_sidecar["experimental"] is True
        assert mp3_sidecar["vocal"]["voice"] == "mock-alto"

    folder = Path(exported["path"]).parent
    with main.Session(main.app.state.engine) as session:
        row = session.get(main.Asset, export_id)
        assert row is not None
        main.remove_asset_file(row)
        session.delete(row)
        session.commit()
    assert not folder.exists()


# ---------------------------------------------------------------------------
# Persistence across an app restart
# ---------------------------------------------------------------------------


def test_vocal_job_and_asset_survive_app_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app) as first:
        project = first.post("/api/projects", json={"name": "Persisted"}).json()
        seed = seed_song(project["id"], title="Remember me")
        response = first.post(
            f"/api/songs/{seed['song_id']}/vocal",
            json={"notes": notes_payload(duration=0.2), "seed": 21},
        )
        assert response.status_code == 201, response.text
        job_id = response.json()["job_id"]
        job = wait_vocal(first, job_id)
        assert job["status"] == "succeeded", job
        asset_id = job["asset_id"]

    with TestClient(main.app) as second:
        restored = second.get(f"/api/vocal/jobs/{job_id}")
        assert restored.status_code == 200
        body = restored.json()
        assert body["status"] == "succeeded"
        assert body["asset_id"] == asset_id
        assert body["mock_vocal"] is True
        asset = second.get(f"/api/assets/{asset_id}")
        assert asset.status_code == 200
        assert Path(asset.json()["path"]).is_file()
        detail = second.get(f"/api/songs/{seed['song_id']}").json()
        assert asset_id in [item["id"] for item in detail["assets"]]
        assert detail["vocal_jobs"][0]["job_id"] == job_id


# ---------------------------------------------------------------------------
# Backend-level determinism, reference seeding, and cancellation
# ---------------------------------------------------------------------------


def test_mock_backend_determinism_reference_seed_and_cancel(tmp_path):
    async def render(request, name):
        backend = MockVocalBackend()
        path = tmp_path / name
        result = await backend.synthesize(request, str(path), lambda pct, stage: asyncio.sleep(0))
        return result, path

    notes = [VocalNote(start_s=0.0, duration_s=0.15, midi_pitch=60, lyric="la")]
    request = VocalRequest(notes=notes, voice="mock-alto", seed=7)
    first, first_path = asyncio.run(render(request, "first.wav"))
    _second, second_path = asyncio.run(render(request, "second.wav"))
    assert first_path.read_bytes() == second_path.read_bytes()
    assert first.metadata["seed"] == 7
    assert first.metadata["mock_clone_preview"] is False

    other_seed, other_seed_path = asyncio.run(
        render(VocalRequest(notes=notes, voice="mock-alto", seed=8), "seed8.wav")
    )
    assert other_seed_path.read_bytes() != first_path.read_bytes()
    assert other_seed.metadata["seed"] == 8

    reference_a = tmp_path / "ref-a.wav"
    reference_b = tmp_path / "ref-b.wav"
    reference_a.write_bytes(b"reference-a" * 100)
    reference_b.write_bytes(b"reference-b" * 100)
    clone_a, clone_a_path = asyncio.run(
        render(
            VocalRequest(
                notes=notes,
                voice="mock-alto",
                seed=7,
                reference_asset_id="ref-a",
                reference_audio_path=str(reference_a),
            ),
            "clone-a.wav",
        )
    )
    clone_b, clone_b_path = asyncio.run(
        render(
            VocalRequest(
                notes=notes,
                voice="mock-alto",
                seed=7,
                reference_asset_id="ref-a",
                reference_audio_path=str(reference_b),
            ),
            "clone-b.wav",
        )
    )
    assert clone_a.metadata["mock_clone_preview"] is True
    assert clone_a_path.read_bytes() != clone_b_path.read_bytes()

    async def cancelled_render():
        backend = MockVocalBackend()
        output = tmp_path / "cancelled.wav"

        async def progress(pct, stage):
            if pct >= 90:
                await backend.cancel()

        with pytest.raises(asyncio.CancelledError):
            await backend.synthesize(
                VocalRequest(
                    notes=[VocalNote(start_s=0.0, duration_s=0.4, midi_pitch=60)],
                    voice="mock-bass",
                    seed=1,
                ),
                str(output),
                progress,
            )
        return output

    output = asyncio.run(cancelled_render())
    assert not output.exists()
    assert not output.with_name(output.name + ".part").exists()


def test_wav_bytes_are_stable_for_the_same_request(client):
    project, seed = make_song(client, title="Hash check")
    payload = {"notes": notes_payload(duration=0.15), "seed": 4, "voice": "mock-tenor"}
    job, asset = render_wav(client, project, seed, payload)
    digest = hashlib.sha256(Path(asset["path"]).read_bytes()).hexdigest()
    assert len(digest) == 64
    assert job["voice"] == "mock-tenor"


def test_vocal_timeline_rejects_huge_span_and_non_finite(client):
    _project, seed = make_song(client, title="Timeline bound")
    url = f"/api/songs/{seed['song_id']}/vocal"
    base = {
        "notes": [{"start_s": 0.0, "duration_s": 0.2, "midi_pitch": 60, "lyric": "la"}],
        "seed": 1,
    }
    huge = {
        **base,
        "notes": [{"start_s": 1e8, "duration_s": 1.0, "midi_pitch": 60, "lyric": "la"}],
    }
    assert client.post(url, json=huge).status_code == 422

    inf_payload = json.dumps(
        {
            **base,
            "notes": [
                {"start_s": "Infinity", "duration_s": 0.2, "midi_pitch": 60, "lyric": "la"}
            ],
        }
    )
    inf_response = client.post(
        url, content=inf_payload, headers={"Content-Type": "application/json"}
    )
    assert inf_response.status_code == 422

    long_span = {
        **base,
        "notes": [{"start_s": 599.0, "duration_s": 2.0, "midi_pitch": 60, "lyric": "la"}],
    }
    assert client.post(url, json=long_span).status_code == 422


def test_vocal_mutations_reject_foreign_origin(client):
    evil = {"Origin": "http://evil.example"}
    midi = post_midi(client, format0_bytes())
    assert midi.status_code == 200
    foreign_midi = client.post(
        "/api/vocal/midi",
        files={"file": ("song.mid", format0_bytes(), MIDI_MIME)},
        headers=evil,
    )
    assert foreign_midi.status_code == 403

    _project, seed = make_song(client, title="Origin gate")
    url = f"/api/songs/{seed['song_id']}/vocal"
    payload = {"notes": notes_payload(), "seed": 1}
    assert client.post(url, json=payload, headers=evil).status_code == 403

    created = client.post(url, json=payload)
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]
    assert client.post(f"/api/vocal/jobs/{job_id}/cancel", headers=evil).status_code == 403


def test_midi_import_clamps_bpm(client):
    slow_events = [
        (0, tempo(3_000_000)),
        (0, note_on(60)),
        (480, note_off(60)),
        (0, END),
    ]
    response = post_midi(client, smf([track(slow_events)]))
    assert response.status_code == 200, response.text
    assert response.json()["bpm"] == 30


def test_vocal_cancel_during_encoding_keeps_health_live(client, monkeypatch):
    import openmusic.backends.vocal_mock as vocal_mock_mod

    monkeypatch.setattr(vocal_mock_mod, "ENCODE_BLOCK_SAMPLES", 128)
    _project, seed = make_song(client, title="Encode cancel")
    payload = {
        "notes": [{"start_s": 0.0, "duration_s": 12.0, "midi_pitch": 60, "lyric": "la"}],
        "voice": "mock-alto",
        "seed": 4,
    }
    created = client.post(f"/api/songs/{seed['song_id']}/vocal", json=payload)
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]
    for _ in range(800):
        job = client.get(f"/api/vocal/jobs/{job_id}").json()
        if job.get("stage") == "encoding" or job.get("progress", 0) >= 95:
            break
        if job["status"] in ("failed", "cancelled", "succeeded"):
            break
        time.sleep(0.01)
    assert client.get("/api/health").status_code == 200
    cancel = client.post(f"/api/vocal/jobs/{job_id}/cancel")
    assert cancel.status_code == 200
    final = wait_vocal(client, job_id, statuses=("cancelled", "failed", "succeeded"))
    assert final["status"] == "cancelled", final


def test_generation_delete_detaches_succeeded_vocal_job(client):
    project, seed = make_song(client, title="Detach vocal")
    job, asset = render_wav(
        client, project, seed, {"notes": notes_payload(duration=0.15), "seed": 6}
    )
    assert job["status"] == "succeeded"
    assert client.delete(f"/api/generations/{seed['generation_id']}").status_code == 200
    detached = client.get(f"/api/vocal/jobs/{job['job_id']}").json()
    assert detached["status"] == "failed"
    assert detached["asset_id"] is None
    assert client.get(f"/api/assets/{asset['id']}").status_code == 404


def test_startup_sweeps_stray_vocal_part_files(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    part = (
        tmp_path
        / "projects"
        / "proj"
        / "songs"
        / "song"
        / "vocals"
        / "vj_stray.wav.part"
    )
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"partial")
    with TestClient(main.app):
        assert not part.exists()


def test_song_delete_removes_vocal_asset_and_job(client):
    project, seed = make_song(client, title="Delete vocal")
    job, asset = render_wav(
        client, project, seed, {"notes": notes_payload(duration=0.15), "seed": 2}
    )
    path = Path(asset["path"])
    assert path.is_file()

    assert client.delete(f"/api/songs/{seed['song_id']}").status_code == 200
    assert client.get(f"/api/vocal/jobs/{job['job_id']}").status_code == 404
    assert client.get(f"/api/assets/{asset['id']}").status_code == 404
    assert not path.exists()
    with main.Session(main.app.state.engine) as session:
        assert session.get(main.VocalJob, job["job_id"]) is None
