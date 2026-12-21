"""Phase 3 acceptance: LoRA dataset/training proxy against a fake ACE-Step server."""

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from phase3_helpers import seed_song

from openmusic import main

BASE_URL = "http://127.0.0.1:8001"


@pytest.fixture
def acestep_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)
    return tmp_path


def install_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        main, "lora_proxy", lambda: main.LoraProxy(BASE_URL, transport=transport)
    )


def seed_project_songs(client, count):
    project = client.post("/api/projects", json={"name": "LoRA"}).json()
    songs = [
        seed_song(project["id"], title=f"Song {index}", prompt=f"prompt {index}")
        for index in range(count)
    ]
    return project, songs


def test_lora_dataset_proxies_scan_save_preprocess(acestep_env, monkeypatch):
    calls = []

    def handler(request):
        payload = json.loads(request.content) if request.content else None
        calls.append((request.url.path, payload))
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if request.url.path == "/v1/dataset/scan":
            return httpx.Response(
                200,
                json={"code": 200, "data": {"message": "Dataset created", "num_samples": 8}},
            )
        if request.url.path == "/v1/dataset/save":
            return httpx.Response(200, json={"code": 200, "data": {"message": "Saved"}})
        if request.url.path == "/v1/dataset/preprocess_async":
            return httpx.Response(
                200, json={"code": 200, "data": {"task_id": "prep-1", "total": 8}}
            )
        if request.url.path == "/v1/dataset/preprocess_status/prep-1":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "task_id": "prep-1",
                        "status": "running",
                        "progress": "Preprocessing 2/8",
                        "current": 2,
                        "total": 8,
                    },
                },
            )
        raise AssertionError(f"unexpected upstream call {request.url.path}")

    install_transport(monkeypatch, handler)
    with TestClient(main.app) as client:
        project, songs = seed_project_songs(client, 8)
        response = client.post(
            "/api/lora/dataset",
            json={
                "name": "My LoRA",
                "song_ids": [song["song_id"] for song in songs],
                "custom_tag": "mystyle",
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["task_id"] == "prep-1"
        tensor_dir = Path(body["tensor_dir"])
        dataset_dir = tensor_dir.parent
        audio_dir = dataset_dir / "audio"
        assert tensor_dir.name == "tensors" and tensor_dir.is_dir()
        assert dataset_dir.is_relative_to(acestep_env)
        copied = sorted(audio_dir.glob("*.wav"))
        assert len(copied) == 8
        assert copied[0].read_bytes() == Path(songs[0]["path"]).read_bytes()

        assert [path for path, _ in calls] == [
            "/health",
            "/v1/dataset/scan",
            "/v1/dataset/save",
            "/v1/dataset/preprocess_async",
        ]
        assert calls[1][1] == {
            "audio_dir": str(audio_dir),
            "dataset_name": "My LoRA",
            "custom_tag": "mystyle",
            "all_instrumental": False,
        }
        assert (audio_dir / f"{copied[0].stem}.caption.txt").is_file()
        assert calls[2][1] == {
            "save_path": str(dataset_dir / "dataset.json"),
            "dataset_name": "My LoRA",
        }
        assert calls[3][1] == {"output_dir": str(tensor_dir)}

        status = client.get("/api/lora/preprocess/prep-1")
        assert status.status_code == 200, status.text
        assert status.json()["status"] == "running"
        assert status.json()["current"] == 2
        assert [path for path, _ in calls[-1:]] == ["/v1/dataset/preprocess_status/prep-1"]
        assert project["id"]


def test_lora_dataset_validation_and_missing_audio(acestep_env, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        raise AssertionError(f"unexpected upstream call {request.url.path}")

    install_transport(monkeypatch, handler)
    with TestClient(main.app) as client:
        project, songs = seed_project_songs(client, 7)
        ids = [song["song_id"] for song in songs]
        assert client.post(
            "/api/lora/dataset", json={"name": "Too few", "song_ids": ids}
        ).status_code == 422
        assert client.post(
            "/api/lora/dataset", json={"name": "Too many", "song_ids": [f"s{i}" for i in range(21)]}
        ).status_code == 422
        assert client.post(
            "/api/lora/dataset", json={"name": "Unknown", "song_ids": [f"s{i}" for i in range(8)]}
        ).status_code == 404

        with main.Session(main.app.state.engine) as session:
            song = main.Song(
                project_id=project["id"],
                title="No audio yet",
                prompt="empty",
                model_id="ace-step-1.5",
            )
            session.add(song)
            session.commit()
            session.refresh(song)
            silent_id = song.id
        response = client.post(
            "/api/lora/dataset",
            json={"name": "Missing audio", "song_ids": [ids[0], silent_id, *ids[1:7]]},
        )
        assert response.status_code == 409, response.text
        assert "no succeeded audio" in response.json()["error"]["message"]
        assert calls == ["/health"] * 2


def test_lora_train_lora_and_lokr_payloads(acestep_env, monkeypatch):
    calls = []

    def handler(request):
        payload = json.loads(request.content) if request.content else None
        calls.append((request.url.path, payload))
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if request.url.path in {"/v1/training/start", "/v1/training/start_lokr"}:
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "message": "Training started",
                        "tensor_dir": payload["tensor_dir"],
                        "output_dir": payload.get("lora_output_dir") or payload.get("output_dir"),
                    },
                },
            )
        raise AssertionError(f"unexpected upstream call {request.url.path}")

    install_transport(monkeypatch, handler)
    tensor_dir = str(acestep_env / "tensors")
    output_dir = str(acestep_env / "runs" / "lora")
    with TestClient(main.app) as client:
        response = client.post(
            "/api/lora/train",
            json={
                "tensor_dir": tensor_dir,
                "type": "lora",
                "lora_rank": 32,
                "lora_alpha": 64,
                "lora_dropout": 0.05,
                "learning_rate": 0.0002,
                "train_epochs": 3,
                "train_batch_size": 2,
                "gradient_accumulation": 4,
                "save_every_n_epochs": 2,
                "training_seed": 7,
                "use_fp8": True,
                "gradient_checkpointing": True,
                "training_shift": 2.5,
                "output_dir": output_dir,
            },
        )
        assert response.status_code == 200, response.text
        assert calls[-1] == (
            "/v1/training/start",
            {
                "tensor_dir": tensor_dir,
                "lora_output_dir": output_dir,
                "lora_rank": 32,
                "lora_alpha": 64,
                "lora_dropout": 0.05,
                "learning_rate": 0.0002,
                "train_epochs": 3,
                "train_batch_size": 2,
                "gradient_accumulation": 4,
                "save_every_n_epochs": 2,
                "training_seed": 7,
                "use_fp8": True,
                "gradient_checkpointing": True,
                "training_shift": 2.5,
            },
        )

        response = client.post(
            "/api/lora/train",
            json={
                "tensor_dir": tensor_dir,
                "type": "lokr",
                "lora_rank": 16,
                "lora_alpha": 32,
                "lora_dropout": 0.2,
                "learning_rate": 0.03,
                "train_epochs": 500,
                "training_seed": 9,
                "use_fp8": True,
                "output_dir": output_dir,
            },
        )
        assert response.status_code == 200, response.text
        assert calls[-1] == (
            "/v1/training/start_lokr",
            {
                "tensor_dir": tensor_dir,
                "output_dir": output_dir,
                "lokr_linear_dim": 16,
                "lokr_linear_alpha": 32,
                "learning_rate": 0.03,
                "train_epochs": 500,
                "training_seed": 9,
            },
        )

        default_output = client.post(
            "/api/lora/train", json={"tensor_dir": tensor_dir, "type": "lora"}
        )
        assert default_output.status_code == 200, default_output.text
        default_path = Path(calls[-1][1]["lora_output_dir"])
        expected_output_root = (acestep_env / "lora" / "output").resolve()
        assert calls[-1][0] == "/v1/training/start"
        assert calls[-1][1]["tensor_dir"] == tensor_dir
        assert default_path.parent == expected_output_root
        assert default_path.name
        assert client.post(
            "/api/lora/train", json={"tensor_dir": tensor_dir, "type": "bogus"}
        ).status_code == 422
        outside = client.post(
            "/api/lora/train",
            json={"tensor_dir": str(acestep_env.parent / "elsewhere"), "type": "lora"},
        )
        assert outside.status_code == 404


def test_lora_status_stop_and_export_proxy(acestep_env, monkeypatch):
    calls = []
    status_data = {
        "is_training": True,
        "current_step": 12,
        "current_loss": 0.25,
        "status": "Epoch 1/2",
        "loss_history": [{"step": 12, "loss": 0.25}],
        "error": None,
        "config": {"lora_rank": 32},
        "tensorboard_url": "http://127.0.0.1:6006",
    }

    def handler(request):
        payload = json.loads(request.content) if request.content else None
        calls.append((request.url.path, payload))
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if request.url.path == "/v1/training/status":
            return httpx.Response(200, json={"code": 200, "data": status_data})
        if request.url.path == "/v1/training/stop":
            return httpx.Response(
                200, json={"code": 200, "data": {"message": "Stopping training..."}}
            )
        if request.url.path == "/v1/training/export":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "message": "LoRA exported successfully",
                        "export_path": payload["export_path"],
                    },
                },
            )
        raise AssertionError(f"unexpected upstream call {request.url.path}")

    install_transport(monkeypatch, handler)
    with TestClient(main.app) as client:
        status = client.get("/api/lora/training/status")
        assert status.status_code == 200, status.text
        assert status.json() == status_data

        stop = client.post("/api/lora/training/stop")
        assert stop.status_code == 200, stop.text
        assert stop.json() == {"message": "Stopping training..."}

        run_dir = str(acestep_env / "runs" / "lora")
        export_dir = str(acestep_env / "lora" / "exports" / "first")
        exported = client.post(
            "/api/lora/export",
            json={"lora_output_dir": run_dir, "export_path": export_dir},
        )
        assert exported.status_code == 200, exported.text
        assert calls[-1] == (
            "/v1/training/export",
            {"lora_output_dir": run_dir, "export_path": export_dir},
        )

        default_export = client.post("/api/lora/export", json={"lora_output_dir": run_dir})
        assert default_export.status_code == 200, default_export.text
        default_path = Path(calls[-1][1]["export_path"])
        assert default_path.is_relative_to(acestep_env / "lora" / "exports")

        blocked = client.post(
            "/api/lora/export",
            json={"lora_output_dir": str(acestep_env.parent / "outside")},
        )
        assert blocked.status_code == 404

        bad_root = client.post(
            "/api/lora/export",
            json={"lora_output_dir": run_dir, "export_path": str(acestep_env)},
        )
        assert bad_root.status_code == 400

        bad_exports = client.post(
            "/api/lora/export",
            json={
                "lora_output_dir": run_dir,
                "export_path": str(acestep_env / "lora" / "exports"),
            },
        )
        assert bad_exports.status_code == 400


def test_lora_surfaces_upstream_error_bodies(acestep_env, monkeypatch):
    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if request.url.path == "/v1/training/start":
            return httpx.Response(400, json={"detail": "tensor_dir not found"})
        if request.url.path == "/v1/dataset/preprocess_status/missing":
            return httpx.Response(404, json={"detail": "Task not found"})
        if request.url.path == "/v1/training/status":
            return httpx.Response(
                200, json={"code": 400, "data": None, "error": "Training not initialized"}
            )
        raise AssertionError(f"unexpected upstream call {request.url.path}")

    install_transport(monkeypatch, handler)
    with TestClient(main.app) as client:
        train = client.post(
            "/api/lora/train",
            json={"tensor_dir": str(acestep_env / "tensors"), "type": "lora"},
        )
        assert train.status_code == 502, train.text
        message = train.json()["error"]["message"]
        assert "HTTP 400" in message and "tensor_dir not found" in message

        missing = client.get("/api/lora/preprocess/missing")
        assert missing.status_code == 404
        assert "Task not found" in missing.json()["error"]["message"]

        status = client.get("/api/lora/training/status")
        assert status.status_code == 502
        assert "Training not initialized" in status.json()["error"]["message"]


def test_lora_requires_acestep_backend_and_reachable_server(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app) as client:
        requests = [
            ("POST", "/api/lora/dataset", {"name": "x", "song_ids": [f"s{i}" for i in range(8)]}),
            ("GET", "/api/lora/preprocess/prep", None),
            ("POST", "/api/lora/train", {"tensor_dir": str(tmp_path / "tensors")}),
            ("GET", "/api/lora/training/status", None),
            ("POST", "/api/lora/training/stop", None),
            ("POST", "/api/lora/export", {"lora_output_dir": str(tmp_path / "run")}),
        ]
        for method, url, body in requests:
            response = client.request(method, url, json=body)
            assert response.status_code == 409, (url, response.text)
            assert response.json()["error"]["message"] == main.LORA_UNAVAILABLE_MESSAGE

        monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
        monkeypatch.setenv("ACESTEP_API_URL", "http://127.0.0.1:1")
        unreachable = client.get("/api/lora/training/status")
        assert unreachable.status_code == 409
        assert unreachable.json()["error"]["message"] == main.LORA_UNAVAILABLE_MESSAGE

    def refused(request):
        raise httpx.ConnectError("connection refused", request=request)

    install_transport(monkeypatch, refused)
    with TestClient(main.app) as client:
        assert client.get("/api/lora/training/status").status_code == 409


def _path_inside(root: Path, value: str) -> bool:
    try:
        return Path(value).resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def make_safe_root_handler(safe_root: Path):
    safe_root = safe_root.resolve()

    def handler(request):
        payload = json.loads(request.content) if request.content else None
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if path == "/v1/dataset/scan":
            audio_dir = str((payload or {}).get("audio_dir", ""))
            if not _path_inside(safe_root, audio_dir):
                return httpx.Response(
                    400, json={"detail": "unsafe directory escapes safe root"}
                )
            labeled = sum(
                1
                for wav in Path(audio_dir).glob("*.wav")
                if (Path(audio_dir) / f"{wav.stem}.caption.txt").is_file()
            )
            if labeled == 0:
                return httpx.Response(400, json={"detail": "No labeled samples"})
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "message": "Dataset created",
                        "num_samples": labeled,
                        "all_instrumental": (payload or {}).get("all_instrumental"),
                    },
                },
            )
        if path == "/v1/dataset/save":
            return httpx.Response(200, json={"code": 200, "data": {"message": "Saved"}})
        if path == "/v1/dataset/preprocess_async":
            total = int((payload or {}).get("total", 8))
            if total == 0:
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "data": {
                            "task_id": "prep-zero",
                            "total": 0,
                            "message": "No labeled samples",
                        },
                    },
                )
            return httpx.Response(
                200, json={"code": 200, "data": {"task_id": "prep-1", "total": total}}
            )
        if path.startswith("/v1/dataset/preprocess_status/"):
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "task_id": "prep-1",
                        "status": "completed",
                        "progress": "8/8",
                        "current": 8,
                        "total": 8,
                    },
                },
            )
        if path in {"/v1/training/start", "/v1/training/start_lokr"}:
            tensor_dir = str((payload or {}).get("tensor_dir", ""))
            if tensor_dir and not _path_inside(safe_root, tensor_dir):
                return httpx.Response(400, json={"detail": "escapes safe root"})
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {"message": "Training started", "tensor_dir": tensor_dir},
                },
            )
        if path == "/v1/training/export":
            export_path = str((payload or {}).get("export_path", ""))
            lora_dir = str((payload or {}).get("lora_output_dir", ""))
            if export_path and not _path_inside(safe_root, export_path):
                return httpx.Response(400, json={"detail": "escapes safe root"})
            if lora_dir and not _path_inside(safe_root, lora_dir):
                return httpx.Response(400, json={"detail": "escapes safe root"})
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "message": "exported",
                        "export_path": (payload or {}).get("export_path"),
                    },
                },
            )
        raise AssertionError(f"unexpected upstream call {path}")

    return handler


def test_lora_workdir_staging_writes_captions_and_succeeds(tmp_path, monkeypatch):
    acestep_dir = tmp_path / "acestep-checkout"
    acestep_dir.mkdir()
    data_dir = tmp_path / "openmusic-data"
    data_dir.mkdir()
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(acestep_dir))
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)
    install_transport(monkeypatch, make_safe_root_handler(acestep_dir))
    with TestClient(main.app) as client:
        project, songs = seed_project_songs(client, 7)
        vocal = seed_song(
            project["id"], title="Vocal take", prompt="sung pop", lyrics="hello world"
        )
        song_ids = [vocal["song_id"], *[song["song_id"] for song in songs]]
        response = client.post(
            "/api/lora/dataset",
            json={"name": "Shared root", "song_ids": song_ids},
        )
        assert response.status_code == 200, response.text
        tensor_dir = Path(response.json()["tensor_dir"])
        assert tensor_dir.is_relative_to(acestep_dir / ".openmusic-lora")
        audio_dir = tensor_dir.parent / "audio"
        first = next(audio_dir.glob("*.wav"))
        assert (audio_dir / f"{first.stem}.caption.txt").read_text(encoding="utf-8")
        assert list(audio_dir.glob("*.lyrics.txt"))


def test_lora_dataset_outside_acestep_safe_root_returns_409(tmp_path, monkeypatch):
    acestep_dir = tmp_path / "acestep-checkout"
    acestep_dir.mkdir()
    data_dir = tmp_path / "elsewhere-data"
    data_dir.mkdir()
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)
    install_transport(monkeypatch, make_safe_root_handler(acestep_dir))
    with TestClient(main.app) as client:
        project, songs = seed_project_songs(client, 8)
        response = client.post(
            "/api/lora/dataset",
            json={"name": "Outside", "song_ids": [song["song_id"] for song in songs]},
        )
        assert response.status_code == 409, response.text
        assert "OPENMUSIC_ACESTEP_WORKDIR" in response.json()["error"]["message"]
        staging_root = data_dir / "lora"
        if staging_root.is_dir():
            assert list(staging_root.iterdir()) == []


def test_lora_preprocess_zero_samples_returns_409(tmp_path, monkeypatch):
    acestep_dir = tmp_path / "acestep-checkout"
    acestep_dir.mkdir()
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(acestep_dir))
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)

    def handler(request):
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if path == "/v1/dataset/scan":
            return httpx.Response(
                200, json={"code": 200, "data": {"message": "ok", "num_samples": 8}}
            )
        if path == "/v1/dataset/save":
            return httpx.Response(200, json={"code": 200, "data": {"message": "Saved"}})
        if path == "/v1/dataset/preprocess_async":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {"task_id": "bogus", "total": 0, "message": "No labeled samples"},
                },
            )
        raise AssertionError(path)

    install_transport(monkeypatch, handler)
    with TestClient(main.app) as client:
        project, songs = seed_project_songs(client, 8)
        response = client.post(
            "/api/lora/dataset",
            json={"name": "Empty preprocess", "song_ids": [song["song_id"] for song in songs]},
        )
        assert response.status_code == 409, response.text
        assert "No labeled samples" in response.json()["error"]["message"]


def make_upstream_acestep_handler(
    safe_root: Path,
    *,
    models_initialized: bool = True,
    fail_init: bool = False,
):
    """Fake handler faithful to ACE-Step 1.5 upstream routes and path_safety."""
    import shutil

    safe_root = safe_root.resolve()
    state = {
        "models_initialized": models_initialized,
        "dataset_ready": False,
        "training": False,
        "last_output_dir": None,
        "calls": [],
    }

    def handler(request):
        payload = json.loads(request.content) if request.content else None
        path = request.url.path
        state["calls"].append((path, payload))

        if path == "/health":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "status": "ok",
                        "service": "ACE-Step API",
                        "models_initialized": state["models_initialized"],
                    },
                },
            )
        if path == "/v1/init":
            if fail_init:
                return httpx.Response(
                    200,
                    json={
                        "code": 500,
                        "data": None,
                        "error": "Model initialization failed: missing checkpoints",
                    },
                )
            state["models_initialized"] = True
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "message": "Model initialization completed",
                        "slot": 1,
                        "loaded_model": "acestep-v15-turbo",
                    },
                },
            )
        if path == "/v1/dataset/scan":
            audio_dir = str((payload or {}).get("audio_dir", "")).strip()
            if not _path_inside(safe_root, audio_dir):
                return httpx.Response(
                    200,
                    json={
                        "code": 400,
                        "data": None,
                        "error": f"❌ Rejected unsafe directory path: {audio_dir}",
                    },
                )
            labeled = sum(
                1
                for wav in Path(audio_dir).glob("*.wav")
                if (Path(audio_dir) / f"{wav.stem}.caption.txt").is_file()
            )
            if labeled == 0:
                return httpx.Response(
                    200,
                    json={"code": 400, "data": None, "error": "No labeled samples"},
                )
            state["dataset_ready"] = True
            return httpx.Response(
                200,
                json={"code": 200, "data": {"message": "Found samples", "num_samples": labeled}},
            )
        if path == "/v1/dataset/save":
            save_path = str((payload or {}).get("save_path", "")).strip()
            if not _path_inside(safe_root, save_path):
                return httpx.Response(
                    200,
                    json={
                        "code": 400,
                        "data": None,
                        "error": (
                            f"❌ Failed to save dataset: Path escapes safe root: {save_path!r}"
                        ),
                    },
                )
            Path(save_path).write_text("{}", encoding="utf-8")
            return httpx.Response(
                200,
                json={"code": 200, "data": {"message": "✅ Saved", "save_path": save_path}},
            )
        if path == "/v1/dataset/preprocess_async":
            if not state["dataset_ready"]:
                return httpx.Response(400, json={"detail": "No dataset loaded"})
            if not state["models_initialized"]:
                return httpx.Response(500, json={"detail": "Model not initialized"})
            out_dir = Path(str((payload or {}).get("output_dir", "")))
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "manifest.json").write_text(
                json.dumps({"num_samples": 8, "samples": ["0.pt"]}), encoding="utf-8"
            )
            return httpx.Response(
                200,
                json={"code": 200, "data": {"task_id": "prep-upstream-1", "total": 8}},
            )
        if path == "/v1/dataset/preprocess_status/prep-upstream-1":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "task_id": "prep-upstream-1",
                        "status": "completed",
                        "progress": "✅ Preprocessed 8/8 samples",
                        "current": 8,
                        "total": 8,
                    },
                },
            )
        if path in {"/v1/training/start", "/v1/training/start_lokr"}:
            if not state["models_initialized"]:
                return httpx.Response(500, json={"detail": "Model not initialized"})
            out_key = "lora_output_dir" if path == "/v1/training/start" else "output_dir"
            output_dir = str((payload or {}).get(out_key, ""))
            tensor_dir = str((payload or {}).get("tensor_dir", ""))
            if not _path_inside(safe_root, output_dir):
                return httpx.Response(
                    200,
                    json={
                        "code": 500,
                        "data": None,
                        "error": (
                            f"Failed to start training: Path escapes safe root: {output_dir!r}"
                        ),
                    },
                )
            if not _path_inside(safe_root, tensor_dir):
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "data": {
                            "message": "Training started",
                            "tensor_dir": tensor_dir,
                            "output_dir": output_dir,
                        },
                    },
                )
            final_dir = Path(output_dir) / "final"
            final_dir.mkdir(parents=True, exist_ok=True)
            weight_name = (
                "adapter_model.safetensors"
                if path == "/v1/training/start"
                else "lokr_weights.safetensors"
            )
            (final_dir / weight_name).write_bytes(b"fake-weights")
            state["training"] = False
            state["last_output_dir"] = output_dir
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "message": "Training started",
                        "tensor_dir": tensor_dir,
                        "output_dir": output_dir,
                    },
                },
            )
        if path == "/v1/training/status":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "is_training": state["training"],
                        "current_step": 10,
                        "current_loss": 0.12,
                        "status": "✅ Training complete!",
                        "loss_history": [{"step": 10, "loss": 0.12}],
                        "error": None,
                        "config": {"lora_rank": 32},
                    },
                },
            )
        if path == "/v1/training/export":
            lora_dir = Path(str((payload or {}).get("lora_output_dir", "")))
            export_path = Path(str((payload or {}).get("export_path", "")))
            final_dir = lora_dir / "final"
            if not final_dir.exists():
                return httpx.Response(
                    404, json={"detail": f"No trained model found in {lora_dir}"}
                )
            export_path.parent.mkdir(parents=True, exist_ok=True)
            if export_path.exists():
                shutil.rmtree(export_path)
            shutil.copytree(final_dir, export_path)
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "message": "LoRA exported successfully",
                        "export_path": str(export_path),
                        "source": str(final_dir),
                    },
                },
            )
        raise AssertionError(f"unexpected upstream call {path}")

    return handler, state


@pytest.mark.parametrize("adapter_type", ["lora", "lokr"])
def test_packaged_user_full_lora_flow_with_workdir_and_lazy_init(
    tmp_path, monkeypatch, adapter_type
):
    """Simulate a packaged user: OPENMUSIC_DATA_DIR outside ACE-Step and lazy --no-init startup."""
    acestep_dir = tmp_path / "ACE-Step-1.5"
    acestep_dir.mkdir()
    data_dir = tmp_path / "AppData" / "OpenMusicStudio"
    data_dir.mkdir(parents=True)
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(acestep_dir))
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)

    handler, state = make_upstream_acestep_handler(acestep_dir, models_initialized=False)
    install_transport(monkeypatch, handler)

    with TestClient(main.app) as client:
        project, songs = seed_project_songs(client, 8)
        dataset_res = client.post(
            "/api/lora/dataset",
            json={
                "name": f"Packaged {adapter_type}",
                "song_ids": [song["song_id"] for song in songs],
                "custom_tag": "mytag",
            },
        )
        assert dataset_res.status_code == 200, dataset_res.text
        tensor_dir = Path(dataset_res.json()["tensor_dir"])
        assert tensor_dir.is_relative_to(acestep_dir / ".openmusic-lora")
        assert state["models_initialized"] is True
        assert [p for p, _ in state["calls"]] == [
            "/health",
            "/v1/dataset/scan",
            "/v1/dataset/save",
            "/v1/init",
            "/v1/dataset/preprocess_async",
        ]
        assert state["calls"][3][1] == {"init_llm": False}

        prep_res = client.get(f"/api/lora/preprocess/{dataset_res.json()['task_id']}")
        assert prep_res.status_code == 200
        assert prep_res.json()["status"] == "completed"

        train_res = client.post(
            "/api/lora/train",
            json={
                "tensor_dir": str(tensor_dir),
                "type": adapter_type,
                "lora_rank": 32,
                "lora_alpha": 64,
                "learning_rate": 0.0001,
                "train_epochs": 2,
            },
        )
        assert train_res.status_code == 200, train_res.text
        output_dir = Path(train_res.json()["output_dir"])
        expected_output_root = (acestep_dir / ".openmusic-lora" / "output").resolve()
        assert output_dir.parent == expected_output_root
        assert output_dir.name

        status_res = client.get("/api/lora/training/status")
        assert status_res.status_code == 200
        assert status_res.json()["is_training"] is False

        export_res = client.post(
            "/api/lora/export",
            json={"lora_output_dir": str(output_dir)},
        )
        assert export_res.status_code == 200, export_res.text
        exported = Path(export_res.json()["export_path"])
        assert exported.is_relative_to(data_dir / "lora" / "exports")
        expected_weights = (
            "adapter_model.safetensors"
            if adapter_type == "lora"
            else "lokr_weights.safetensors"
        )
        assert (exported / expected_weights).read_bytes() == b"fake-weights"
        assert project["id"]


def test_lora_train_initializes_lazy_acestep_when_started_directly(tmp_path, monkeypatch):
    acestep_dir = tmp_path / "ACE-Step-1.5"
    acestep_dir.mkdir()
    data_dir = tmp_path / "AppData" / "OpenMusicStudio"
    data_dir.mkdir(parents=True)
    tensor_dir = acestep_dir / ".openmusic-lora" / "run-1" / "tensors"
    tensor_dir.mkdir(parents=True)

    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(acestep_dir))
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)

    handler, state = make_upstream_acestep_handler(acestep_dir, models_initialized=False)
    install_transport(monkeypatch, handler)

    with TestClient(main.app) as client:
        train_res = client.post(
            "/api/lora/train",
            json={
                "tensor_dir": str(tensor_dir),
                "type": "lora",
                "output_dir": str(acestep_dir / ".openmusic-lora" / "custom-run"),
            },
        )
        assert train_res.status_code == 200, train_res.text
        assert [p for p, _ in state["calls"]] == [
            "/health",
            "/v1/init",
            "/v1/training/start",
        ]


def test_lora_path_safety_with_workdir_blocks_escapes_and_blank_paths(tmp_path, monkeypatch):
    acestep_dir = tmp_path / "ACE-Step-1.5"
    acestep_dir.mkdir()
    checkpoints_dir = acestep_dir / "checkpoints"
    checkpoints_dir.mkdir()
    staging_root = acestep_dir / ".openmusic-lora"
    staging_root.mkdir()
    data_dir = tmp_path / "AppData" / "OpenMusicStudio"
    data_dir.mkdir(parents=True)

    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(acestep_dir))
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)

    handler, _state = make_upstream_acestep_handler(acestep_dir, models_initialized=True)
    install_transport(monkeypatch, handler)

    valid_tensors = staging_root / "ds1" / "tensors"
    with TestClient(main.app) as client:
        for bad in (
            str(checkpoints_dir),
            str(acestep_dir / "acestep"),
            str(acestep_dir),
            str(staging_root),
            str(data_dir),
            str(staging_root / ".." / "checkpoints"),
            str(tmp_path / "outside"),
        ):
            assert (
                client.post(
                    "/api/lora/train", json={"tensor_dir": bad, "type": "lora"}
                ).status_code
                == 404
            ), bad
            assert (
                client.post(
                    "/api/lora/train",
                    json={"tensor_dir": str(valid_tensors), "output_dir": bad, "type": "lora"},
                ).status_code
                == 404
            ), bad
            assert (
                client.post(
                    "/api/lora/export", json={"lora_output_dir": bad}
                ).status_code
                == 404
            ), bad

        for blank in ("", "   ", "bad\x00path"):
            assert (
                client.post(
                    "/api/lora/train", json={"tensor_dir": blank, "type": "lora"}
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/api/lora/train",
                    json={"tensor_dir": str(valid_tensors), "output_dir": blank, "type": "lora"},
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/api/lora/export", json={"lora_output_dir": blank}
                ).status_code
                == 422
            )

        assert (
            client.post(
                "/api/lora/export",
                json={"lora_output_dir": str(staging_root / "output"), "export_path": "   "},
            ).status_code
            == 400
        )


def test_lora_train_and_export_map_safe_root_and_init_errors(tmp_path, monkeypatch):
    acestep_dir = tmp_path / "ACE-Step-1.5"
    acestep_dir.mkdir()
    data_dir = tmp_path / "AppData" / "OpenMusicStudio"
    data_dir.mkdir(parents=True)
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)

    handler, _state = make_upstream_acestep_handler(acestep_dir, models_initialized=True)
    install_transport(monkeypatch, handler)

    with TestClient(main.app) as client:
        train = client.post(
            "/api/lora/train",
            json={"tensor_dir": str(data_dir / "tensors"), "type": "lora"},
        )
        assert train.status_code == 409, train.text
        assert "OPENMUSIC_ACESTEP_WORKDIR" in train.json()["error"]["message"]

    monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(acestep_dir))
    fail_handler, _ = make_upstream_acestep_handler(
        acestep_dir, models_initialized=False, fail_init=True
    )
    install_transport(monkeypatch, fail_handler)
    with TestClient(main.app) as client:
        project, songs = seed_project_songs(client, 8)
        ds = client.post(
            "/api/lora/dataset",
            json={"name": "Init fail", "song_ids": [song["song_id"] for song in songs]},
        )
        assert ds.status_code == 502, ds.text
        assert "Model initialization failed" in ds.json()["error"]["message"]
        # Failed dataset preparation cleans up its staged directory.
        staging_dir = acestep_dir / ".openmusic-lora"
        assert list(staging_dir.iterdir()) == []
        assert project["id"]

        blank_name = client.post(
            "/api/lora/dataset",
            json={"name": "   ", "song_ids": [song["song_id"] for song in songs]},
        )
        assert blank_name.status_code == 422

    # Export safe-root error mapping when upstream rejects export_path / lora_output_dir.
    monkeypatch.delenv("OPENMUSIC_ACESTEP_WORKDIR", raising=False)
    install_transport(monkeypatch, make_safe_root_handler(acestep_dir))
    with TestClient(main.app) as client:
        exp = client.post(
            "/api/lora/export",
            json={"lora_output_dir": str(data_dir / "runs" / "lora")},
        )
        assert exp.status_code == 409, exp.text
        assert "OPENMUSIC_ACESTEP_WORKDIR" in exp.json()["error"]["message"]

    # Invalid OPENMUSIC_ACESTEP_WORKDIR surfaces 422 cleanly.
    monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(tmp_path / "does-not-exist"))
    with TestClient(main.app) as client:
        bad_wd = client.post(
            "/api/lora/train",
            json={"tensor_dir": str(data_dir / "tensors"), "type": "lora"},
        )
        assert bad_wd.status_code == 422


@pytest.mark.parametrize(
    "stage,response",
    [
        (
            "/v1/dataset/save",
            httpx.Response(
                200,
                json={
                    "code": 400,
                    "data": None,
                    "error": "❌ Failed to save dataset: Path escapes safe root: 'ds.json'",
                },
            ),
        ),
        (
            "/v1/dataset/save",
            httpx.Response(400, json={"detail": "Path escapes safe root"}),
        ),
        (
            "/v1/dataset/preprocess_async",
            httpx.Response(
                200,
                json={
                    "code": 500,
                    "data": None,
                    "error": "Path escapes safe root: 'tensors'",
                },
            ),
        ),
        (
            "/v1/dataset/preprocess_async",
            httpx.Response(400, json={"detail": "❌ Rejected unsafe directory path"}),
        ),
    ],
)
def test_lora_dataset_save_and_preprocess_map_safe_root_to_409(
    tmp_path, monkeypatch, stage, response
):
    acestep_dir = tmp_path / "ACE-Step-1.5"
    acestep_dir.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(acestep_dir))
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)

    def handler(request):
        path = request.url.path
        if path == "/health":
            return httpx.Response(
                200, json={"code": 200, "data": {"status": "ok", "models_initialized": True}}
            )
        if path == stage:
            return response
        if path == "/v1/dataset/scan":
            return httpx.Response(
                200, json={"code": 200, "data": {"message": "ok", "num_samples": 8}}
            )
        if path == "/v1/dataset/save":
            return httpx.Response(200, json={"code": 200, "data": {"message": "Saved"}})
        raise AssertionError(f"unexpected upstream call {path}")

    install_transport(monkeypatch, handler)
    with TestClient(main.app) as client:
        _project, songs = seed_project_songs(client, 8)
        res = client.post(
            "/api/lora/dataset",
            json={"name": "Safe root stage test", "song_ids": [song["song_id"] for song in songs]},
        )
        assert res.status_code == 409, res.text
        assert res.json()["error"]["message"] == main.ACESTEP_WORKDIR_CONFLICT_MESSAGE
        assert list((acestep_dir / ".openmusic-lora").iterdir()) == []


def test_lora_preprocess_status_maps_safe_root_and_preserves_other_errors(
    acestep_env, monkeypatch
):
    def handler(request):
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if path == "/v1/dataset/preprocess_status/prep-safe-root-body":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "task_id": "prep-safe-root-body",
                        "status": "failed",
                        "progress": "Failed: Path escapes safe root: 'tensors'",
                        "error": "Path escapes safe root: 'tensors'",
                        "current": 0,
                        "total": 8,
                    },
                },
            )
        if path == "/v1/dataset/preprocess_status/prep-safe-root-http":
            return httpx.Response(400, json={"detail": "Path escapes safe root"})
        if path == "/v1/dataset/preprocess_status/prep-other-fail":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "task_id": "prep-other-fail",
                        "status": "failed",
                        "progress": "Failed: Corrupt audio file",
                        "error": "Corrupt audio file",
                        "current": 1,
                        "total": 8,
                    },
                },
            )
        raise AssertionError(path)

    install_transport(monkeypatch, handler)
    with TestClient(main.app) as client:
        for task_id in ("prep-safe-root-body", "prep-safe-root-http"):
            res = client.get(f"/api/lora/preprocess/{task_id}")
            assert res.status_code == 409, res.text
            assert res.json()["error"]["message"] == main.ACESTEP_WORKDIR_CONFLICT_MESSAGE

        other = client.get("/api/lora/preprocess/prep-other-fail")
        assert other.status_code == 200, other.text
        assert other.json()["status"] == "failed"
        assert other.json()["error"] == "Corrupt audio file"


@pytest.mark.parametrize("with_workdir", [False, True])
def test_lora_default_training_output_isolates_sequential_and_concurrent_jobs(
    tmp_path, monkeypatch, with_workdir
):
    acestep_dir = tmp_path / "ACE-Step-1.5"
    acestep_dir.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)
    if with_workdir:
        monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(acestep_dir))
        staging_root = (acestep_dir / ".openmusic-lora").resolve()
        safe_root = acestep_dir
    else:
        monkeypatch.delenv("OPENMUSIC_ACESTEP_WORKDIR", raising=False)
        staging_root = (data_dir / "lora").resolve()
        safe_root = data_dir

    tensor_dir = staging_root / "ds-1" / "tensors"
    tensor_dir.mkdir(parents=True)
    run_counter = 0

    def handler(request):
        nonlocal run_counter
        payload = json.loads(request.content) if request.content else None
        path = request.url.path
        if path == "/health":
            return httpx.Response(
                200, json={"code": 200, "data": {"status": "ok", "models_initialized": True}}
            )
        if path in {"/v1/training/start", "/v1/training/start_lokr"}:
            out_key = "lora_output_dir" if path == "/v1/training/start" else "output_dir"
            out_dir = Path(str((payload or {})[out_key]))
            assert _path_inside(safe_root, str(out_dir))
            run_counter += 1
            final_dir = out_dir / "final"
            final_dir.mkdir(parents=True, exist_ok=True)
            (final_dir / "adapter_model.safetensors").write_bytes(f"weights-{run_counter}".encode())
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "message": "Training started",
                        "tensor_dir": str(tensor_dir),
                        "output_dir": str(out_dir),
                    },
                },
            )
        if path == "/v1/training/export":
            lora_dir = Path(str((payload or {})["lora_output_dir"]))
            export_path = Path(str((payload or {})["export_path"]))
            export_path.mkdir(parents=True, exist_ok=True)
            (export_path / "adapter_model.safetensors").write_bytes(
                (lora_dir / "final" / "adapter_model.safetensors").read_bytes()
            )
            return httpx.Response(
                200,
                json={"code": 200, "data": {"export_path": str(export_path)}},
            )
        raise AssertionError(path)

    install_transport(monkeypatch, handler)
    expected_output_parent = (staging_root / "output").resolve()

    with TestClient(main.app) as client:
        first = client.post(
            "/api/lora/train", json={"tensor_dir": str(tensor_dir), "type": "lora"}
        )
        second = client.post(
            "/api/lora/train", json={"tensor_dir": str(tensor_dir), "type": "lokr"}
        )
        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        first_dir = Path(first.json()["output_dir"])
        second_dir = Path(second.json()["output_dir"])
        assert first_dir.parent == expected_output_parent
        assert second_dir.parent == expected_output_parent
        assert first_dir != second_dir

        # Prior run's artifacts survive subsequent job and export independently.
        exp1 = client.post("/api/lora/export", json={"lora_output_dir": str(first_dir)})
        exp2 = client.post("/api/lora/export", json={"lora_output_dir": str(second_dir)})
        assert exp1.status_code == 200, exp1.text
        assert exp2.status_code == 200, exp2.text
        assert (Path(exp1.json()["export_path"]) / "adapter_model.safetensors").read_bytes() == (
            b"weights-1"
        )
        assert (Path(exp2.json()["export_path"]) / "adapter_model.safetensors").read_bytes() == (
            b"weights-2"
        )

    async def run_concurrent() -> list[httpx.Response]:
        async with main.app.router.lifespan_context(main.app):
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8000"
            ) as async_client:
                return await asyncio.gather(
                    *[
                        async_client.post(
                            "/api/lora/train",
                            json={"tensor_dir": str(tensor_dir), "type": "lora"},
                        )
                        for _ in range(5)
                    ]
                )

    concurrent_responses = asyncio.run(run_concurrent())
    concurrent_dirs = []
    for res in concurrent_responses:
        assert res.status_code == 200, res.text
        out = Path(res.json()["output_dir"])
        assert out.parent == expected_output_parent
        concurrent_dirs.append(out)
    assert len(set(concurrent_dirs)) == 5
    assert first_dir not in concurrent_dirs
    assert second_dir not in concurrent_dirs


def _create_dir_link(link: Path, target: Path) -> None:
    """Create a directory symlink, falling back to an NTFS junction on Windows."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except OSError:
        if os.name == "nt":
            import _winapi

            if hasattr(_winapi, "CreateJunction"):
                _winapi.CreateJunction(str(target), str(link))
                return
        pytest.skip("Symlinks and NTFS junctions are unavailable in this environment")


def _unlink_dir_link(link: Path) -> None:
    """Remove a symlink or junction without deleting the target directory contents."""
    is_junction = hasattr(link, "is_junction") and link.is_junction()
    if link.is_symlink() or is_junction:
        link.unlink()


def test_lora_symlink_and_junction_containment(tmp_path, monkeypatch):
    acestep_dir = tmp_path / "ACE-Step-1.5"
    acestep_dir.mkdir()
    checkpoints_dir = acestep_dir / "checkpoints"
    checkpoints_dir.mkdir()
    (checkpoints_dir / "model.bin").write_bytes(b"ckpt")
    staging_root = acestep_dir / ".openmusic-lora"
    staging_root.mkdir()
    valid_tensors = staging_root / "ds1" / "tensors"
    valid_tensors.mkdir(parents=True)

    data_dir = tmp_path / "AppData" / "OpenMusicStudio"
    exports_root = data_dir / "lora" / "exports"
    exports_root.mkdir(parents=True)

    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("preserve", encoding="utf-8")

    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(acestep_dir))
    monkeypatch.setenv("ACESTEP_API_URL", BASE_URL)

    handler, state = make_upstream_acestep_handler(acestep_dir, models_initialized=True)
    install_transport(monkeypatch, handler)

    links: list[Path] = []
    try:
        staging_escape = staging_root / "escape-outside"
        _create_dir_link(staging_escape, outside)
        links.append(staging_escape)

        staging_ckpt_escape = staging_root / "escape-ckpt"
        _create_dir_link(staging_ckpt_escape, checkpoints_dir)
        links.append(staging_ckpt_escape)

        data_escape = data_dir / "escape-outside"
        _create_dir_link(data_escape, outside)
        links.append(data_escape)

        data_ckpt_escape = data_dir / "escape-ckpt"
        _create_dir_link(data_ckpt_escape, checkpoints_dir)
        links.append(data_ckpt_escape)

        export_escape = exports_root / "escape-outside"
        _create_dir_link(export_escape, outside)
        links.append(export_escape)

        export_self = exports_root / "escape-self"
        _create_dir_link(export_self, exports_root)
        links.append(export_self)

        with TestClient(main.app) as client:
            for bad in (
                str(staging_escape),
                str(staging_escape / "tensors"),
                str(staging_ckpt_escape),
                str(staging_ckpt_escape / "sub"),
                str(data_escape),
                str(data_escape / "tensors"),
                str(data_ckpt_escape),
            ):
                assert (
                    client.post(
                        "/api/lora/train", json={"tensor_dir": bad, "type": "lora"}
                    ).status_code
                    == 404
                ), bad
                assert (
                    client.post(
                        "/api/lora/train",
                        json={"tensor_dir": str(valid_tensors), "output_dir": bad, "type": "lora"},
                    ).status_code
                    == 404
                ), bad
                assert (
                    client.post("/api/lora/export", json={"lora_output_dir": bad}).status_code
                    == 404
                ), bad

            run_dir = staging_root / "valid-run"
            run_dir.mkdir(parents=True)
            for bad_export in (
                str(export_escape),
                str(export_escape / "nested"),
                str(export_self),
            ):
                assert (
                    client.post(
                        "/api/lora/export",
                        json={"lora_output_dir": str(run_dir), "export_path": bad_export},
                    ).status_code
                    == 400
                ), bad_export

            # Poisoned staging/output/exports roots via symlink or junction are blocked too.
            poisoned_output = staging_root / "output"
            _create_dir_link(poisoned_output, outside)
            links.append(poisoned_output)
            assert (
                client.post(
                    "/api/lora/train", json={"tensor_dir": str(valid_tensors), "type": "lora"}
                ).status_code
                == 404
            )
            _unlink_dir_link(poisoned_output)
            links.remove(poisoned_output)

            # Only /health checks should have run; no escaping path reached upstream start/export.
            assert all(p == "/health" for p, _ in state["calls"]), state["calls"]

            # Poisoned .openmusic-lora root blocks dataset staging before writing anything.
            poisoned_staging = tmp_path / "ACE-Step-Poisoned"
            poisoned_staging.mkdir()
            poisoned_lora = poisoned_staging / ".openmusic-lora"
            _create_dir_link(poisoned_lora, outside)
            links.append(poisoned_lora)
            monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(poisoned_staging))
            _project, songs = seed_project_songs(client, 8)
            ds_res = client.post(
                "/api/lora/dataset",
                json={"name": "Poisoned root", "song_ids": [song["song_id"] for song in songs]},
            )
            assert ds_res.status_code == 404, ds_res.text

            # Poisoned data_dir/lora root blocks default export before creating outside dirs.
            poisoned_data = tmp_path / "Data-Poisoned"
            poisoned_data.mkdir()
            poisoned_data_lora = poisoned_data / "lora"
            _create_dir_link(poisoned_data_lora, outside)
            links.append(poisoned_data_lora)
            monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(poisoned_data))
            monkeypatch.setenv("OPENMUSIC_ACESTEP_WORKDIR", str(acestep_dir))
            poisoned_exp = client.post(
                "/api/lora/export",
                json={"lora_output_dir": str(run_dir)},
            )
            assert poisoned_exp.status_code == 400, poisoned_exp.text
            assert not (outside / "exports").exists()

        assert sentinel.read_text(encoding="utf-8") == "preserve"
        assert [p.name for p in outside.iterdir()] == ["sentinel.txt"]
    finally:
        for link in reversed(links):
            _unlink_dir_link(link)


@pytest.mark.parametrize(
    "loaded_model",
    ["acestep-v15-xl-turbo", "acestep-v15-base", "acestep-v15-sft"],
)
def test_lora_train_rejects_non_turbo_loaded_model(acestep_env, monkeypatch, loaded_model):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={"code": 200, "data": {"status": "ok", "loaded_model": loaded_model}},
            )
        if request.url.path == "/v1/training/start":
            return httpx.Response(200, json={"code": 200, "data": {"message": "Training started"}})
        raise AssertionError(request.url.path)

    install_transport(monkeypatch, handler)
    tensor_dir = str(acestep_env / "tensors")
    with TestClient(main.app) as client:
        response = client.post("/api/lora/train", json={"tensor_dir": tensor_dir, "type": "lora"})
        assert response.status_code == 422, response.text
        assert "turbo" in response.json()["error"]["message"].casefold()
        assert calls == ["/health"]


def test_lora_train_accepts_turbo_loaded_model(acestep_env, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={"code": 200, "data": {"status": "ok", "loaded_model": "acestep-v15-turbo"}},
            )
        if request.url.path == "/v1/training/start":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {"message": "Training started", "tensor_dir": tensor_dir},
                },
            )
        raise AssertionError(request.url.path)

    install_transport(monkeypatch, handler)
    tensor_dir = str(acestep_env / "tensors")
    with TestClient(main.app) as client:
        response = client.post("/api/lora/train", json={"tensor_dir": tensor_dir, "type": "lora"})
        assert response.status_code == 200, response.text
        assert calls == ["/health", "/v1/training/start"]


@pytest.mark.parametrize(
    "status_text,expected_fragment",
    [
        ("Failed: Model must be non-quantized for training", "INT8"),
        ("Training error: requires non-quantized weights", "non-quantized"),
        ("CUDA out of memory while allocating", "12 GB"),
        ("Stopped: out of memory", "train_batch_size=1"),
    ],
)
def test_lora_training_status_maps_actionable_errors(
    acestep_env, monkeypatch, status_text, expected_fragment
):
    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if request.url.path == "/v1/training/status":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "is_training": False,
                        "current_step": 3,
                        "current_loss": None,
                        "status": status_text,
                        "loss_history": [],
                        "error": None,
                        "config": None,
                    },
                },
            )
        raise AssertionError(request.url.path)

    install_transport(monkeypatch, handler)
    with TestClient(main.app) as client:
        response = client.get("/api/lora/training/status")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == status_text
        assert body["error"] and expected_fragment.casefold() in body["error"].casefold()


def test_lora_mutations_require_same_origin(acestep_env, monkeypatch):
    def handler(request):
        raise AssertionError(f"unexpected upstream call {request.url.path}")

    install_transport(monkeypatch, handler)
    foreign = {"Origin": "http://evil.example"}
    with TestClient(main.app) as client:
        for url, payload in (
            ("/api/lora/dataset", {"name": "x", "song_ids": [f"s{i}" for i in range(8)]}),
            ("/api/lora/train", {"tensor_dir": str(acestep_env / "tensors"), "type": "lora"}),
            ("/api/lora/training/stop", {}),
            ("/api/lora/export", {"lora_output_dir": str(acestep_env / "run")}),
        ):
            res = client.post(url, json=payload, headers=foreign)
            assert res.status_code == 403, (url, res.text)
