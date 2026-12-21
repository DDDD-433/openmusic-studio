"""Offline API/UI contract tests for SoulX vocal wiring (fail-closed gate stopgap).

Live GPU inference, Windows service install, and model-registry gates are
explicitly unverified here. SoulX render and voice listing stay blocked in
main.py until registry and license-gate integration exists.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import struct
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from phase3_helpers import seed_song

from openmusic import main
from openmusic.backends.vocal import (
    SOULX_VOICE_ID,
    VOCAL_CLONE_CONSENT_STATEMENT,
    VOCAL_CLONE_REAL_CONSENT_STATEMENT,
    VocalNote,
    VocalRequest,
)
from openmusic.backends.vocal_mock import MOCK_VOICE_PRESETS, MockVocalBackend
from openmusic.backends.vocal_soulx import SOULX_SAMPLE_RATE, SoulxHealth, SoulxVocalBackend


def make_pcm16_wav(seconds: float = 2.5, *, freq_hz: float = 220.0) -> bytes:
    rate = SOULX_SAMPLE_RATE
    frames = max(1, int(round(seconds * rate)))
    samples = [
        int(round(6000 * math.sin(2.0 * math.pi * freq_hz * idx / rate)))
        for idx in range(frames)
    ]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        f.writeframes(struct.pack(f"<{frames}h", *samples))
    return buf.getvalue()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.delenv("OPENMUSIC_FFMPEG_PATH", raising=False)
    with TestClient(main.app) as client:
        yield client


def make_song(client, *, title="SoulX wiring"):
    project = client.post("/api/projects", json={"name": "Vocal wiring"}).json()
    seed = seed_song(project["id"], title=title)
    ref = Path(seed["path"])
    ref.write_bytes(make_pcm16_wav(2.5))
    return project, seed


def notes_payload():
    return [
        {"start_s": 0.0, "duration_s": 0.35, "midi_pitch": 60, "lyric": "la"},
        {"start_s": 0.35, "duration_s": 0.35, "midi_pitch": 64, "lyric": "loo"},
    ]


def soulx_payload(seed, *, transcript: str = "la loo dry reference line"):
    return {
        "notes": notes_payload(),
        "voice": SOULX_VOICE_ID,
        "reference_transcript": transcript,
        "reference_language": "en",
        "reference": {
            "asset_id": seed["asset_id"],
            "consent": {
                "confirmed": True,
                "statement": VOCAL_CLONE_REAL_CONSENT_STATEMENT,
            },
            "reference_transcript": transcript,
            "reference_language": "en",
        },
    }


def test_soulx_render_gate_blocks_before_service_or_jobs(client, monkeypatch):
    _project, seed = make_song(client)

    async def fail_if_called(self):
        pytest.fail("SoulX service must not be contacted while the vocal gate is closed")

    monkeypatch.setattr(SoulxVocalBackend, "service_health", fail_if_called)
    probe_called = False

    async def fail_probe():
        nonlocal probe_called
        probe_called = True
        pytest.fail("probe_soulx_vocal_service must not run for blocked SoulX renders")

    monkeypatch.setattr(main, "probe_soulx_vocal_service", fail_probe)

    response = client.post(
        f"/api/songs/{seed['song_id']}/vocal",
        json=soulx_payload(seed),
    )
    assert response.status_code == 409, response.text
    message = response.json()["error"]["message"].casefold()
    assert "registry" in message
    assert "license" in message
    assert probe_called is False
    with main.Session(main.app.state.engine) as session:
        assert (
            session.exec(main.select(main.VocalJob)).all()  # type: ignore[arg-type]
            == []
        )


def test_soulx_render_gate_blocks_even_with_wrong_consent(client):
    """Gate is evaluated before consent validation for SoulX voice."""
    _project, seed = make_song(client)
    payload = soulx_payload(seed)
    payload["reference"]["consent"]["statement"] = VOCAL_CLONE_CONSENT_STATEMENT
    response = client.post(f"/api/songs/{seed['song_id']}/vocal", json=payload)
    assert response.status_code == 409, response.text
    assert "registry" in response.json()["error"]["message"].casefold()


def test_vocal_voices_never_advertises_soulx_while_gate_closed(client, monkeypatch):
    body = client.get("/api/vocal/voices").json()
    assert body["total"] == len(MOCK_VOICE_PRESETS)
    assert body["soulx"]["available"] is False
    assert body["soulx"]["status"] == "blocked"
    assert not any(item["id"] == SOULX_VOICE_ID for item in body["items"])
    assert "registry" in (body["soulx"]["detail"] or "").casefold()

    async def ok(self):
        return SoulxHealth(status="ok", ready=True)

    async def fail_probe():
        pytest.fail("probe_soulx_vocal_service must not run while the vocal gate is closed")

    monkeypatch.setattr(SoulxVocalBackend, "service_health", ok)
    monkeypatch.setattr(main, "probe_soulx_vocal_service", fail_probe)
    body = client.get("/api/vocal/voices").json()
    assert body["total"] == len(MOCK_VOICE_PRESETS)
    assert not any(item["id"] == SOULX_VOICE_ID for item in body["items"])
    assert body["soulx"]["available"] is False


def test_mock_vocal_still_works_with_clone_consent(client):
    _project, seed = make_song(client)
    mock_voice = MOCK_VOICE_PRESETS[0]["id"]
    payload = {
        "notes": notes_payload(),
        "voice": mock_voice,
        "reference": {
            "asset_id": seed["asset_id"],
            "consent": {
                "confirmed": True,
                "statement": VOCAL_CLONE_CONSENT_STATEMENT,
            },
        },
    }
    created = client.post(f"/api/songs/{seed['song_id']}/vocal", json=payload)
    assert created.status_code == 201, created.text


def export_provenance(client, asset_id: str) -> dict:
    exported = client.post("/api/exports", json={"asset_id": asset_id, "format": "wav"})
    assert exported.status_code == 200, exported.text
    export_asset = client.get(f"/api/assets/{exported.json()['export_id']}").json()
    return json.loads(
        Path(export_asset["path"]).with_suffix(".json").read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("backend", ["mock", "acestep"])
def test_non_vocal_audio_export_omits_vocal_provenance(client, backend):
    project, seed = make_song(client, title=f"Export {backend}")
    with main.Session(main.app.state.engine) as session:
        asset = session.get(main.Asset, seed["asset_id"])
        assert asset is not None
        metadata = json.loads(asset.metadata_json)
        metadata["backend"] = backend
        metadata.pop("mock_vocal", None)
        asset.metadata_json = json.dumps(metadata)
        session.add(asset)
        session.commit()

    provenance = export_provenance(client, seed["asset_id"])
    assert "experimental" not in provenance
    assert "vocal" not in provenance
    assert provenance["backend"] == backend
    assert provenance["mock"] is (backend == "mock")


def test_soulx_cross_project_reference_blocked_by_gate(client):
    project_a = client.post("/api/projects", json={"name": "Reference"}).json()
    seed_a = seed_song(project_a["id"], title="Reference song")
    project_b = client.post("/api/projects", json={"name": "Target"}).json()
    seed_b = seed_song(project_b["id"], title="Target song")
    payload = soulx_payload(seed_b)
    payload["reference"]["asset_id"] = seed_a["asset_id"]
    response = client.post(f"/api/songs/{seed_b['song_id']}/vocal", json=payload)
    assert response.status_code == 409, response.text
    assert "registry" in response.json()["error"]["message"].casefold()


def test_run_vocal_job_fails_closed_for_soulx_backend(client, tmp_path, monkeypatch):
    project, seed = make_song(client)
    notes = [
        VocalNote(start_s=0.0, duration_s=0.35, midi_pitch=60, lyric="la"),
        VocalNote(start_s=0.35, duration_s=0.35, midi_pitch=64, lyric="loo"),
    ]
    request = VocalRequest(notes=notes, voice=SOULX_VOICE_ID)
    job_id = "vj_gate_closed"
    output_path = tmp_path / "vocals" / f"{job_id}.wav"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with main.Session(main.app.state.engine) as session:
        session.add(
            main.VocalJob(
                id=job_id,
                song_id=seed["song_id"],
                project_id=project["id"],
                voice=SOULX_VOICE_ID,
                request_json=request.model_dump_json(),
                backend="soulx",
            )
        )
        session.commit()

    async def fail_synthesize(*_args, **_kwargs):  # noqa: ARG001
        pytest.fail("SoulX synthesize must not run while the vocal gate is closed")

    backend = MockVocalBackend()
    monkeypatch.setattr(backend, "synthesize", fail_synthesize)
    asyncio.run(main.run_vocal_job(job_id, output_path, backend))

    with main.Session(main.app.state.engine) as session:
        job = session.get(main.VocalJob, job_id)
        assert job is not None
        assert job.status == "failed"
        assert job.error is not None
        assert "registry" in job.error.casefold()