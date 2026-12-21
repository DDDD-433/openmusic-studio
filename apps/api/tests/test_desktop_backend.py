"""Desktop packaging: SPA static serving, CLI entry, process backend selection."""

import importlib
import inspect
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openmusic import main

LOOPBACK = "http://127.0.0.1:8000"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.delenv("OPENMUSIC_WEB_DIST", raising=False)
    with TestClient(main.app, base_url=LOOPBACK) as client:
        yield client


def write_web_build(root: Path) -> Path:
    dist = root / "web-dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>OpenMusic</title>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok')", encoding="utf-8")
    return dist


def test_import_main_does_not_crash_on_spa_routes():
    """FastAPI rejects FileResponse | JSONResponse unions; Response + response_model=None is ok."""
    import openmusic.main as mod

    paths = {getattr(route, "path", None) for route in mod.app.routes}
    assert "/" in paths
    assert "/assets/{asset_path:path}" in paths
    spa = next(route for route in mod.app.routes if getattr(route, "path", None) == "/")
    assert getattr(spa, "response_model", object()) is None


def test_static_assets_and_deep_links(tmp_path, monkeypatch):
    dist = write_web_build(tmp_path)
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.setenv("OPENMUSIC_WEB_DIST", str(dist))
    with TestClient(main.app, base_url=LOOPBACK) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "OpenMusic" in index.text
        asset = client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "console.log" in asset.text
        deep = client.get("/studio/song/abc")
        assert deep.status_code == 200
        assert deep.text == index.text
        # Raw /assets/../index.html is normalized by the client to /index.html; probe encodings.
        for path in (
            "/assets/..%2Findex.html",
            "/assets/%2e%2e/index.html",
            "/assets/%2e%2e%2findex.html",
        ):
            leaked = client.get(path)
            assert leaked.status_code == 404, path
            assert "OpenMusic" not in leaked.text
            assert "console.log" not in leaked.text
        assert client.get("/index.html").status_code == 404


def test_unknown_api_stays_404_when_spa_present(tmp_path, monkeypatch):
    dist = write_web_build(tmp_path)
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.setenv("OPENMUSIC_WEB_DIST", str(dist))
    with TestClient(main.app, base_url=LOOPBACK) as client:
        response = client.get("/api/does-not-exist")
        assert response.status_code == 404
        body = response.json()
        assert "error" in body


def test_missing_web_build_returns_json_503(tmp_path, monkeypatch):
    missing = tmp_path / "no-dist"
    missing.mkdir()
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.setenv("OPENMUSIC_WEB_DIST", str(missing))
    with TestClient(main.app, base_url=LOOPBACK) as client:
        for path in ("/", "/studio", "/assets/app.js"):
            response = client.get(path)
            assert response.status_code == 503, path
            assert response.headers["content-type"].startswith("application/json")
            assert response.json()["error"]["code"] == "web_build_missing"


def test_entry_args_host_and_port(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    parser = main.build_arg_parser()
    defaults = parser.parse_args([])
    assert defaults.host == "127.0.0.1"
    assert defaults.port == 0
    with pytest.raises(SystemExit):
        parser.parse_args(["--port", "not-a-port"])
    with pytest.raises(SystemExit):
        parser.parse_args(["--port", "99999"])
    with pytest.raises(SystemExit):
        parser.parse_args(["--port", "-1"])
    args = parser.parse_args(["--host", "127.0.0.1", "--port", "0", "--data-dir", str(tmp_path)])
    assert args.host == "127.0.0.1"
    assert args.port == 0
    assert args.data_dir == tmp_path

    with pytest.raises(SystemExit) as exc:
        main.main(["--host", "0.0.0.0", "--port", "0", "--data-dir", str(tmp_path)])
    assert exc.value.code == 2

    log_path = main.api_log_path(tmp_path)
    config = main.configure_file_logging(log_path)
    assert log_path.is_file() or log_path.parent.is_dir()
    assert config["handlers"]["file"]["filename"] == str(log_path)
    assert "StreamHandler" not in json.dumps(config)


def test_backend_switch_and_health_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.setenv("ACESTEP_API_URL", "http://127.0.0.1:9")
    with TestClient(main.app, base_url=LOOPBACK) as client:
        health = client.get("/api/health").json()
        assert health["backends"]["music"] == "mock"
        assert health["backends"]["music_available"] is True

        switched = client.post("/api/backend", json={"music": "acestep"})
        assert switched.status_code == 200, switched.text
        body = switched.json()
        assert body["status"] == "ok"
        assert body["backends"]["music"] == "acestep"
        assert body["backends"]["music_available"] is False
        assert "music_url" in body["backends"]

        again = client.get("/api/health").json()
        assert again["backends"]["music"] == "acestep"
        assert again["backends"]["music_available"] is False

        back = client.post("/api/backend", json={"music": "mock"}).json()
        assert back["backends"]["music"] == "mock"


def test_backend_switch_rejected_while_generation_active(client):
    sentinel = object()
    main.app.state.jobs["active"] = (sentinel, sentinel)
    try:
        blocked = client.post("/api/backend", json={"music": "acestep"})
        assert blocked.status_code == 409
        assert client.get("/api/health").json()["backends"]["music"] == "mock"
    finally:
        main.app.state.jobs.pop("active", None)


def test_host_allowance_rules():
    assert main.host_allowed("127.0.0.1", "127.0.0.1")
    assert main.host_allowed("localhost", "127.0.0.1")
    assert main.host_allowed("testserver", "testclient")
    assert not main.host_allowed("testserver", "127.0.0.1")
    assert not main.host_allowed("evil.example", "testclient")
    assert not main.host_allowed("evil.example", "127.0.0.1")


def test_legacy_testclient_testserver_host_allowed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app) as client:
        assert client.get("/api/health").status_code == 200


def test_nonlocal_host_rejected_on_get(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app, base_url=LOOPBACK) as client:
        nonlocal_host = client.get("/api/health", headers={"Host": "evil.example"})
        assert nonlocal_host.status_code == 403
        assert nonlocal_host.json()["error"]["message"] == "Host is not allowed"

        attacker = client.get(
            "/api/health",
            headers={"Host": "evil.example", "Origin": "http://evil.example"},
        )
        assert attacker.status_code == 403

        assert client.get("/api/projects", headers={"Host": "attacker.invalid"}).status_code == 403


def test_same_origin_and_dns_rebinding_rejection(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app, base_url=LOOPBACK) as client:
        # No Origin: local scripts / Electron still allowed.
        assert client.post("/api/backend", json={"music": "mock"}).status_code == 200

        # DNS rebinding: matching Host/Origin that are not loopback.
        rebind = client.post(
            "/api/backend",
            json={"music": "acestep"},
            headers={"Origin": "http://evil.example", "Host": "evil.example"},
        )
        assert rebind.status_code == 403

        # Cross-origin Origin against loopback Host.
        cross = client.post(
            "/api/backend",
            json={"music": "acestep"},
            headers={"Origin": "http://evil.example", "Host": "127.0.0.1:8000"},
        )
        assert cross.status_code == 403

        # Scheme mismatch.
        scheme = client.post(
            "/api/backend",
            json={"music": "acestep"},
            headers={"Origin": "https://127.0.0.1:8000", "Host": "127.0.0.1:8000"},
        )
        assert scheme.status_code == 403

        # Port mismatch.
        port = client.post(
            "/api/backend",
            json={"music": "acestep"},
            headers={"Origin": "http://127.0.0.1:9999", "Host": "127.0.0.1:8000"},
        )
        assert port.status_code == 403

        # Matching loopback Origin/Host/scheme/port allowed.
        allowed = client.post(
            "/api/backend",
            json={"music": "acestep"},
            headers={"Origin": "http://127.0.0.1:8000", "Host": "127.0.0.1:8000"},
        )
        assert allowed.status_code == 200
        assert allowed.json()["backends"]["music"] == "acestep"


def test_generation_cancel_requires_same_origin(client):
    def queued_generation() -> str:
        with main.Session(main.app.state.engine) as session:
            job = main.Generation(song_id="cancel-test", version=1, input_json="{}")
            session.add(job)
            session.commit()
            session.refresh(job)
            return job.id

    denied_id = queued_generation()
    denied = client.post(
        f"/api/generations/{denied_id}/cancel",
        headers={"Origin": "http://evil.example", "Host": "127.0.0.1:8000"},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["message"] == "Cross-origin requests are not allowed"
    with main.Session(main.app.state.engine) as session:
        job = session.get(main.Generation, denied_id)
        assert job.status == "queued"
        assert job.cancel_requested is False

    same_origin_id = queued_generation()
    same_origin = client.post(
        f"/api/generations/{same_origin_id}/cancel",
        headers={"Origin": "http://127.0.0.1:8000", "Host": "127.0.0.1:8000"},
    )
    assert same_origin.status_code == 200
    assert same_origin.json() == {"cancelling": True}
    with main.Session(main.app.state.engine) as session:
        assert session.get(main.Generation, same_origin_id).status == "cancelled"

    no_origin_id = queued_generation()
    no_origin = client.post(f"/api/generations/{no_origin_id}/cancel")
    assert no_origin.status_code == 200
    assert no_origin.json() == {"cancelling": True}
    with main.Session(main.app.state.engine) as session:
        assert session.get(main.Generation, no_origin_id).status == "cancelled"


def test_pinned_backend_survives_mid_request_switch(tmp_path, monkeypatch):
    """Pinned selection must survive a mid-request backend override."""
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.setenv("ACESTEP_API_URL", "http://127.0.0.1:9")

    async def switch_during_ensure(model_id, params, selected):
        assert selected == "mock"
        main._music_backend_override = "acestep"
        assert main.music_backend() == "acestep"

    monkeypatch.setattr(main, "ensure_backend", switch_during_ensure)
    import license_helpers

    with TestClient(main.app, base_url=LOOPBACK) as client:
        project = client.post("/api/projects", json={"name": "Pin"}).json()
        license_helpers.accept_model_license(client, "ace-step-1.5", project["id"])
        response = client.post(
            "/api/songs",
            json={
                "project_id": project["id"],
                "prompt": "pin me",
                "model_id": "ace-step-1.5",
                "params": {"duration_s": 1},
            },
        )
        assert response.status_code == 201, response.text
        job_id = response.json()["generation"]["id"]
        job = None
        for _ in range(100):
            job = client.get(f"/api/generations/{job_id}").json()
            if job["status"] in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(0.1)
        assert job is not None and job["status"] == "succeeded", job
        asset_id = json.loads(job["output_json"])["asset_id"]
        asset = client.get(f"/api/assets/{asset_id}").json()
        assert asset["metadata"]["backend"] == "mock"
        assert main.music_backend() == "acestep"


def test_make_backend_pin_ignores_process_override(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "acestep")
    monkeypatch.setenv("ACESTEP_API_URL", "http://127.0.0.1:8001")
    previous = main._music_backend_override
    try:
        main._music_backend_override = "acestep"
        pinned = main.make_backend(tmp_path / "out.wav", selected="mock")
        assert pinned.name == "mock"
        assert main.make_backend(tmp_path / "out2.wav").name == "acestep"
    finally:
        main._music_backend_override = previous


def test_env_backend_isolation_across_clients(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app, base_url=LOOPBACK) as first:
        assert first.post("/api/backend", json={"music": "acestep"}).status_code == 200
        assert first.get("/api/health").json()["backends"]["music"] == "acestep"
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    with TestClient(main.app, base_url=LOOPBACK) as second:
        assert second.get("/api/health").json()["backends"]["music"] == "mock"


def test_frozen_models_and_web_paths(tmp_path, monkeypatch):
    meipass = tmp_path / "meipass"
    models = meipass / "models"
    licenses = models / "licenses"
    licenses.mkdir(parents=True)
    web = meipass / "web" / "assets"
    web.mkdir(parents=True)
    registry = {
        "models": [
            {
                "id": "ace-step-1.5",
                "name": "ACE-Step 1.5",
                "task": "music",
                "tier": "A",
                "backend": "acestep",
                "version": "1.5",
                "weights_license": "MIT",
                "commercial_ok": True,
                "revenue_cap_usd": None,
                "mau_cap": None,
                "territory_exclusions": [],
                "attribution_required": True,
                "watermark_required": False,
                "source_url": "https://example.com",
                "license_url": "https://example.com/LICENSE",
                "license_snapshot": "licenses/ace.txt",
                "notes": "frozen",
            }
        ]
    }
    (models / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
    (licenses / "ace.txt").write_text("MIT frozen snapshot", encoding="utf-8")
    (meipass / "web" / "index.html").write_text("<html>frozen</html>", encoding="utf-8")
    (web / "app.js").write_text("frozen", encoding="utf-8")

    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.delenv("OPENMUSIC_WEB_DIST", raising=False)
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")

    assert main.models_dir() == models.resolve()
    assert main.web_dist_dir() == (meipass / "web").resolve()
    assert main.registry()[0]["id"] == "ace-step-1.5"
    snapshot = main.snapshot_path(main.registry()[0]).read_text(encoding="utf-8")
    assert snapshot == "MIT frozen snapshot"

    with TestClient(main.app, base_url=LOOPBACK) as client:
        assert "frozen" in client.get("/").text
        assert client.get("/assets/app.js").text == "frozen"
        assert client.get("/api/models").json()["total"] == 1
        assert client.get("/api/licenses/ace-step-1.5").text == "MIT frozen snapshot"


def test_web_dist_env_overrides_meipass(tmp_path, monkeypatch):
    meipass = tmp_path / "meipass"
    (meipass / "web").mkdir(parents=True)
    (meipass / "web" / "index.html").write_text("bundled", encoding="utf-8")
    env_dist = write_web_build(tmp_path)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setenv("OPENMUSIC_WEB_DIST", str(env_dist))
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    assert main.web_dist_dir() == env_dist.resolve()
    with TestClient(main.app, base_url=LOOPBACK) as client:
        assert "OpenMusic" in client.get("/").text


def test_main_dunder_uses_absolute_import():
    entry = importlib.import_module("openmusic.__main__")
    source = Path(inspect.getfile(entry)).read_text(encoding="utf-8")
    assert "from openmusic.main import main" in source
    assert "from .main" not in source
    assert entry.main is main.main
