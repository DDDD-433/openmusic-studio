"""Pinned completeness for ace-step-1.5; every other snapshot stays incomplete."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openmusic import main

VERIFIED_MODEL_ID = "ace-step-1.5"
INCOMPLETE_MARKER = "REPLACE WITH FULL LICENSE TEXT BEFORE SHIPPING"
PINNED_MIT_SHA256 = "05a6bce42a62636d2cfb24139cc008b6b899754e244175814bb5dd2f4a485357"
PINNED_NANO_SHA256 = "97648cbc67d6ed6a68ebc6a31b06c0741ff73a2abb13cc18abffd81f26cd5dd4"
PINNED_QWEN_APACHE_SHA256 = (
    "832dd9e00a68dd83b3c3fb9f5588dad7dcf337a0db50f7d9483f310cd292e92e"
)
PINNED_HF_REVISION = "19671f406d603126926c1b7e2adc169acbcade22"
PINNED_GH_COMMIT = "ca1e85fe9430179831e6bc6be790c332190a3866"

REPO_ROOT = Path(__file__).resolve().parents[3]
SNAPSHOT_REL = "models/licenses/ace-step-1.5-MIT.txt"
MANIFEST = REPO_ROOT / "models/licenses/licenses.json"


def _lf_bytes(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _canonical_snapshot_bytes() -> bytes:
    return _lf_bytes((REPO_ROOT / SNAPSHOT_REL).read_bytes())


def _section_body(text: str, begin: str, end: str) -> bytes:
    start = text.index(begin)
    sha_line = text.index("\nSHA-256: ", start)
    body_start = text.index("\n", sha_line + 1) + 1
    body_end = text.index(f"\n{end}", body_start)
    return text[body_start:body_end].encode("utf-8")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app) as test_client:
        yield test_client


def test_ace_step_snapshot_is_complete_and_pinned(client):
    model = main.find_model(VERIFIED_MODEL_ID)
    canonical = _canonical_snapshot_bytes()
    text = canonical.decode("utf-8")

    assert main.snapshot_incomplete(model) is False
    assert INCOMPLETE_MARKER not in text.upper()
    assert PINNED_GH_COMMIT in text
    assert PINNED_HF_REVISION in text
    assert PINNED_MIT_SHA256 in text
    assert "Copyright 2024 Alibaba Cloud" in text
    assert "acestep-5Hz-lm-1.7B" in text and "bundled" in text.lower()
    assert "nano-vllm" in text
    assert hashlib.sha256(
        _section_body(
            text,
            "--- BEGIN MIT LICENSE (ace-step/ACE-Step-1.5 LICENSE)",
            "--- END MIT LICENSE (ace-step/ACE-Step-1.5 LICENSE)",
        )
    ).hexdigest() == PINNED_MIT_SHA256
    assert hashlib.sha256(
        _section_body(text, "--- BEGIN MIT LICENSE (nano-vllm", "--- END MIT LICENSE (nano-vllm")
    ).hexdigest() == PINNED_NANO_SHA256
    assert hashlib.sha256(
        _section_body(
            text,
            "--- BEGIN APACHE LICENSE 2.0 (Qwen/Qwen3-0.6B-Base LICENSE)",
            "--- END APACHE LICENSE 2.0 (Qwen/Qwen3-0.6B-Base LICENSE)",
        )
    ).hexdigest() == PINNED_QWEN_APACHE_SHA256
    assert hashlib.sha256(
        _section_body(
            text,
            "--- BEGIN APACHE LICENSE 2.0 (Qwen/Qwen3-1.7B LICENSE)",
            "--- END APACHE LICENSE 2.0 (Qwen/Qwen3-1.7B LICENSE)",
        )
    ).hexdigest() == PINNED_QWEN_APACHE_SHA256
    assert "LICENSE-2.0.txt" not in text
    assert "resolve/main/LICENSE" not in text
    assert "AMAP-ML/DCW" in text

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    ace = next(s for s in manifest["snapshots"] if s["model_id"] == VERIFIED_MODEL_ID)
    assert ace["verified_complete"] is True
    assert ace["snapshot_sha256"] == main.snapshot_digest(model)

    listed = next(
        m for m in client.get("/api/models").json()["items"] if m["id"] == VERIFIED_MODEL_ID
    )
    assert listed["license_snapshot_incomplete"] is False
    assert listed["license_snapshot_hash"] == main.snapshot_digest(model)
    assert listed["license_accepted"] is False

    served = _lf_bytes(client.get(f"/api/licenses/{VERIFIED_MODEL_ID}").content)
    assert served == canonical


def test_ace_step_license_acceptance_required_for_generation(client, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    project = client.post("/api/projects", json={"name": "License gate"}).json()
    denied = client.post(
        "/api/songs",
        json={"project_id": project["id"], "prompt": "test", "model_id": VERIFIED_MODEL_ID},
    )
    assert denied.status_code == 409
    assert "Accept the current archived license" in denied.text

    model = main.find_model(VERIFIED_MODEL_ID)
    digest = main.snapshot_digest(model)
    assert client.post(
        f"/api/models/{VERIFIED_MODEL_ID}/accept-license",
        json={"license_hash": digest, "project_id": project["id"], "confirmed": True},
    ).status_code == 200
    allowed = client.post(
        "/api/songs",
        json={"project_id": project["id"], "prompt": "test", "model_id": VERIFIED_MODEL_ID},
    )
  # Backend may be unavailable (503) after acceptance passes; 201 only if acestep reachable.
    assert allowed.status_code in {201, 503}


def test_other_snapshots_remain_incomplete(client):
    project = client.post("/api/projects", json={"name": "Other licenses"}).json()
    models = client.get("/api/models").json()["items"]
    others = [m for m in models if m["id"] != VERIFIED_MODEL_ID]
    for model in others:
        assert model["license_snapshot_incomplete"] is True, model["id"]
        text = client.get(f"/api/licenses/{model['id']}").text
        assert INCOMPLETE_MARKER in text.upper(), model["id"]
        assert (
            client.post(
                f"/api/models/{model['id']}/accept-license",
                json={
                    "license_hash": "sha256:" + "0" * 64,
                    "project_id": project["id"],
                    "confirmed": True,
                },
            ).status_code
            == 409
        ), model["id"]