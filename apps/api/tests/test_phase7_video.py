"""Phase 7 acceptance: video uploads, FFmpeg composition jobs, provenance, exports.

Every functional test uses a Python-backed ffmpeg shim; the machine's real FFmpeg
is never invoked.
"""

import json
import os
import sys
import time
import wave
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openmusic import main, video_assembly

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP = b"RIFF" + (72).to_bytes(4, "little") + b"WEBP" + b"\x00" * 64
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64

SHIM_SCRIPT = """import json
import os
import pathlib
import sys
import time

args = sys.argv[1:]
with open(os.environ["OPENMUSIC_VIDEO_SHIM_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\\n")
if os.environ.get("OPENMUSIC_VIDEO_SHIM_FAIL") == "1":
    sys.stderr.write("shim exploded\\n")
    sys.stderr.flush()
    sys.exit(1)
target = pathlib.Path(args[-1])
target.parent.mkdir(parents=True, exist_ok=True)
marker = os.environ.get("OPENMUSIC_VIDEO_SHIM_MARKER")
if marker:
    pathlib.Path(marker).write_text(str(os.getpid()), encoding="utf-8")
heartbeat = os.environ.get("OPENMUSIC_VIDEO_SHIM_HEARTBEAT")
linger = os.environ.get("OPENMUSIC_VIDEO_SHIM_LINGER") == "1"
seconds = float(os.environ.get("OPENMUSIC_VIDEO_SHIM_SECONDS", "0"))
if linger:
    target.write_bytes(b"PART")
    while True:
        if heartbeat:
            with open(heartbeat, "a", encoding="utf-8") as handle:
                handle.write("x")
        print("out_time_us=1000000", flush=True)
        time.sleep(0.05)
steps = max(0, int(seconds / 0.05))
for index in range(steps):
    if heartbeat:
        with open(heartbeat, "a", encoding="utf-8") as handle:
            handle.write("x")
    print(f"out_time_us={min((index + 1) * 50000, 1000000)}", flush=True)
    time.sleep(0.05)
target.write_bytes(b"SHIMVIDEO")
"""


class ShimPaths:
    def __init__(self, root: Path) -> None:
        self.dir = root
        self.log = root / "args.jsonl"
        self.marker = root / "marker.txt"
        self.heartbeat = root / "heartbeat.txt"
        self.batch = root / "ffmpeg.bat"

    def calls(self) -> list[list[str]]:
        if not self.log.is_file():
            return []
        return [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def last_call(self) -> list[str]:
        calls = self.calls()
        assert calls, "no ffmpeg shim invocation was recorded"
        return calls[-1]


def install_video_shim(
    root: Path,
    monkeypatch,
    *,
    seconds: float = 0.0,
    linger: bool = False,
) -> ShimPaths:
    """Install the established ffmpeg .bat/.py shim with JSON argv logging."""
    shim = ShimPaths(root / "video-ffmpeg-shim")
    shim.dir.mkdir(parents=True, exist_ok=True)
    script = shim.dir / "shim.py"
    script.write_text(SHIM_SCRIPT, encoding="utf-8")
    shim.batch.write_text(
        f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="ascii"
    )
    monkeypatch.setenv("OPENMUSIC_FFMPEG_PATH", str(shim.batch))
    monkeypatch.setenv("OPENMUSIC_VIDEO_SHIM_LOG", str(shim.log))
    monkeypatch.setenv("OPENMUSIC_VIDEO_SHIM_MARKER", str(shim.marker))
    monkeypatch.setenv("OPENMUSIC_VIDEO_SHIM_HEARTBEAT", str(shim.heartbeat))
    monkeypatch.setenv("OPENMUSIC_VIDEO_SHIM_SECONDS", str(seconds))
    monkeypatch.setenv("OPENMUSIC_VIDEO_SHIM_LINGER", "1" if linger else "0")
    monkeypatch.setenv("OPENMUSIC_VIDEO_SHIM_FAIL", "0")
    return shim


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    monkeypatch.delenv("OPENMUSIC_TTS_BACKEND", raising=False)
    install_video_shim(tmp_path, monkeypatch)
    with TestClient(main.app) as client:
        yield client


def shim_for(tmp_path: Path) -> ShimPaths:
    return ShimPaths(tmp_path / "video-ffmpeg-shim")


def make_project(client, name="Video Lab"):
    response = client.post("/api/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def upload_media(client, project_id, files):
    return client.post(
        "/api/video/uploads",
        data={"project_id": project_id},
        files=files,
    )


def upload_images(client, project_id, count=1):
    files = [
        ("file", (f"image-{index}.png", PNG, "image/png"))
        for index in range(count)
    ]
    response = upload_media(client, project_id, files)
    assert response.status_code == 201, response.text
    return [item["id"] for item in response.json()["items"]]


def upload_footage(client, project_id, *, payload=MP4, mime="video/mp4", name="clip.mp4"):
    response = upload_media(
        client, project_id, [("file", (name, payload, mime))]
    )
    assert response.status_code == 201, response.text
    return response.json()["items"][0]


def wav_bytes(seconds=1.0, rate=8000):
    stream = BytesIO()
    with wave.open(stream, "wb") as output:
        output.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        output.writeframes(b"\x00\x00" * int(rate * seconds))
    return stream.getvalue()


def seed_asset(
    project_id,
    kind,
    *,
    model=None,
    seconds=1.0,
    metadata_extra=None,
):
    engine = main.app.state.engine
    with main.Session(engine) as session:
        path = main.data_dir() / "seed" / f"{kind}-{main.uid()}.wav"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(wav_bytes(seconds))
        metadata = {
            "backend": "mock",
            "mock": True,
            "duration_s": seconds,
        }
        if model is not None:
            metadata["model"] = model
        if metadata_extra:
            metadata.update(metadata_extra)
        asset = main.Asset(
            project_id=project_id,
            kind=kind,
            path=str(path),
            mime="audio/wav",
            duration_s=seconds,
            metadata_json=json.dumps(metadata),
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        return asset.id


def wait_job(client, job_id, statuses=("succeeded", "failed", "cancelled"), attempts=900):
    job = None
    for _ in range(attempts):
        response = client.get(f"/api/video/jobs/{job_id}")
        assert response.status_code == 200, response.text
        job = response.json()
        if job["status"] in statuses:
            return job
        time.sleep(0.01)
    pytest.fail(f"video job timed out: {job}")


def compose(client, body):
    return client.post("/api/video", json=body)


def render(client, project_id, **overrides):
    body = {
        "project_id": project_id,
        "title": "Render",
        "duck_music": True,
        "normalize_loudness": True,
        "resolution": "1280x720",
        "fps": 24,
    }
    body.update(overrides)
    response = compose(client, body)
    assert response.status_code == 201, response.text
    job = wait_job(client, response.json()["job_id"])
    assert job["status"] == "succeeded", job
    return job


def test_upload_images_footage_list_and_delete(client):
    project = make_project(client)
    response = upload_media(
        client,
        project["id"],
        [
            ("file", ("one.png", PNG, "image/png")),
            ("file", ("two.jpg", JPEG, "image/jpeg")),
            ("file", ("clip.mp4", MP4, "video/mp4")),
        ],
    )
    assert response.status_code == 201, response.text
    items = response.json()["items"]
    assert response.json()["total"] == 3
    assert [item["kind"] for item in items] == ["image", "image", "footage"]
    assert [item["mime"] for item in items] == ["image/png", "image/jpeg", "video/mp4"]
    for item in items:
        assert Path(item["path"]).is_relative_to(
            main.data_dir() / "projects" / project["id"] / "video" / "media"
        )
        assert Path(item["path"]).is_file()
        assert item["metadata"]["uploaded"] is True
        assert item["metadata"]["size_bytes"] > 0
    assert items[0]["metadata"]["original_filename"] == "one.png"

    listed = client.get(f"/api/video/media?project_id={project['id']}")
    assert listed.status_code == 200
    assert listed.json()["total"] == 3

    deleted = client.delete(f"/api/video/media/{items[0]['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True}
    assert not Path(items[0]["path"]).exists()
    assert client.get(f"/api/video/media?project_id={project['id']}").json()["total"] == 2
    assert client.get("/api/assets/" + items[0]["id"]).status_code == 404
    assert client.delete("/api/video/media/does-not-exist").status_code == 404
    assert client.get("/api/video/media?project_id=missing").status_code == 404

    query_upload = client.post(
        f"/api/video/uploads?project_id={project['id']}",
        files=[("file", ("query.webp", WEBP, "image/webp"))],
    )
    assert query_upload.status_code == 201, query_upload.text
    assert query_upload.json()["asset_id"] == query_upload.json()["asset_ids"][0]


def test_upload_rejects_mime_empty_signature_and_oversize(client, monkeypatch):
    project = make_project(client)
    gif = upload_media(
        client, project["id"], [("file", ("a.gif", b"GIF89a" + b"\x00" * 16, "image/gif"))]
    )
    assert gif.status_code == 422
    assert "not allowed" in gif.json()["error"]["message"]

    empty = upload_media(
        client, project["id"], [("file", ("a.png", b"", "image/png"))]
    )
    assert empty.status_code == 422
    assert "empty" in empty.json()["error"]["message"]

    fake = upload_media(
        client, project["id"], [("file", ("a.png", b"not an image", "image/png"))]
    )
    assert fake.status_code == 422
    assert "valid" in fake.json()["error"]["message"]

    monkeypatch.setattr(main, "VIDEO_IMAGE_MAX_BYTES", 32)
    oversized_image = upload_media(
        client, project["id"], [("file", ("a.png", PNG, "image/png"))]
    )
    assert oversized_image.status_code == 422
    assert "limit" in oversized_image.json()["error"]["message"]

    monkeypatch.setattr(main, "VIDEO_FOOTAGE_MAX_BYTES", 32)
    oversized_footage = upload_media(
        client, project["id"], [("file", ("a.mp4", MP4, "video/mp4"))]
    )
    assert oversized_footage.status_code == 422
    assert "limit" in oversized_footage.json()["error"]["message"]


def test_upload_count_caps_and_missing_fields(client, monkeypatch):
    project = make_project(client)
    monkeypatch.setattr(main, "VIDEO_MAX_IMAGES", 1)
    two_images = upload_media(
        client,
        project["id"],
        [
            ("file", ("a.png", PNG, "image/png")),
            ("file", ("b.png", PNG, "image/png")),
        ],
    )
    assert two_images.status_code == 422
    assert "maximum 1" in two_images.json()["error"]["message"]
    assert upload_media(
        client, project["id"], [("file", ("a.png", PNG, "image/png"))]
    ).status_code == 201
    second = upload_media(
        client, project["id"], [("file", ("b.png", PNG, "image/png"))]
    )
    assert second.status_code == 422

    monkeypatch.setattr(main, "VIDEO_MAX_FOOTAGE", 1)
    assert upload_media(
        client, project["id"], [("file", ("a.mp4", MP4, "video/mp4"))]
    ).status_code == 201
    assert upload_media(
        client, project["id"], [("file", ("b.webm", WEBM, "video/webm"))]
    ).status_code == 422

    assert upload_media(client, project["id"], []).status_code == 422
    missing_project = client.post(
        "/api/video/uploads", files=[("file", ("a.png", PNG, "image/png"))]
    )
    assert missing_project.status_code == 422
    assert "project_id" in missing_project.json()["error"]["message"]
    unknown_project = upload_media(
        client, "missing", [("file", ("a.png", PNG, "image/png"))]
    )
    assert unknown_project.status_code == 404


def test_upload_and_delete_are_same_origin(client):
    project = make_project(client)
    foreign = {"Origin": "http://evil.example"}
    response = client.post(
        "/api/video/uploads",
        data={"project_id": project["id"]},
        files=[("file", ("a.png", PNG, "image/png"))],
        headers=foreign,
    )
    assert response.status_code == 403
    image_id = upload_images(client, project["id"])[0]
    assert client.delete(f"/api/video/media/{image_id}", headers=foreign).status_code == 403


def test_video_endpoints_missing_ffmpeg_exact_409(client, tmp_path, monkeypatch):
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    with main.Session(main.app.state.engine) as session:
        job = main.VideoJob(
            project_id=project["id"],
            title="Existing",
            request_json=json.dumps({"project_id": project["id"]}),
            ffmpeg_path="ffmpeg",
            ffmpeg_source="PATH",
        )
        session.add(job)
        session.commit()
        session.refresh(job)
        job_id = job.id

    monkeypatch.setenv("OPENMUSIC_FFMPEG_PATH", str(tmp_path / "missing-ffmpeg"))
    calls = {
        "upload": client.post(
            "/api/video/uploads",
            data={"project_id": project["id"]},
            files=[("file", ("a.png", PNG, "image/png"))],
        ),
        "media": client.get(f"/api/video/media?project_id={project['id']}"),
        "delete": client.delete(f"/api/video/media/{image_id}"),
        "create": compose(
            client, {"project_id": project["id"], "image_asset_ids": [image_id]}
        ),
        "job": client.get(f"/api/video/jobs/{job_id}"),
        "cancel": client.post(f"/api/video/jobs/{job_id}/cancel"),
    }
    for name, response in calls.items():
        assert response.status_code == 409, (name, response.text)
        assert (
            response.json()["error"]["message"] == main.FFMPEG_MISSING_MESSAGE
        ), name
    system = client.get("/api/system").json()
    assert system["ffmpeg"] == {"found": False, "path": None}
    assert system["video"] == {
        "available": False,
        "hint": main.FFMPEG_MISSING_MESSAGE,
    }


def test_composition_validation(client):
    project = make_project(client)
    other = make_project(client, "Other")
    image_id = upload_images(client, project["id"])[0]
    other_image = upload_images(client, other["id"])[0]
    music_id = seed_asset(project["id"], "audio", model="ace-step-1.5")
    audio_as_image = compose(
        client,
        {"project_id": project["id"], "image_asset_ids": [music_id]},
    )
    assert audio_as_image.status_code == 422
    assert "kind 'image'" in audio_as_image.json()["error"]["message"]

    no_visual = compose(client, {"project_id": project["id"]})
    assert no_visual.status_code == 422
    assert "image_asset_ids" in no_visual.json()["error"]["message"]

    both = compose(
        client,
        {
            "project_id": project["id"],
            "image_asset_ids": [image_id],
            "footage_asset_id": "a_footage",
        },
    )
    assert both.status_code == 422
    assert "not both" in both.json()["error"]["message"]

    unknown = compose(
        client,
        {"project_id": project["id"], "image_asset_ids": ["a_missing"]},
    )
    assert unknown.status_code == 404

    cross_project = compose(
        client,
        {"project_id": project["id"], "image_asset_ids": [other_image]},
    )
    assert cross_project.status_code == 422
    assert "does not belong" in cross_project.json()["error"]["message"]

    missing_asset = compose(
        client,
        {"project_id": project["id"], "image_asset_ids": ["a_missing"]},
    )
    assert missing_asset.status_code == 404

    missing_file = upload_images(client, project["id"])[0]
    stored = client.get(f"/api/assets/{missing_file}").json()
    Path(stored["path"]).unlink()
    gone = compose(
        client,
        {"project_id": project["id"], "image_asset_ids": [missing_file]},
    )
    assert gone.status_code == 404
    assert "missing" in gone.json()["error"]["message"]

    wrong_audio_role = compose(
        client,
        {
            "project_id": project["id"],
            "image_asset_ids": [image_id],
            "music_asset_ids": [seed_asset(project["id"], "speech", model="kokoro-82m")],
        },
    )
    assert wrong_audio_role.status_code == 422
    assert "kind 'audio'" in wrong_audio_role.json()["error"]["message"]

    bad_resolution = compose(
        client,
        {
            "project_id": project["id"],
            "image_asset_ids": [image_id],
            "resolution": "1279x720",
        },
    )
    assert bad_resolution.status_code == 422
    bad_fps = compose(
        client,
        {"project_id": project["id"], "image_asset_ids": [image_id], "fps": 0},
    )
    assert bad_fps.status_code == 422


def test_slideshow_render_honest_stages_and_ordered_inputs(client, tmp_path):
    project = make_project(client)
    images = upload_images(client, project["id"], count=3)
    narration_one = seed_asset(
        project["id"], "speech", model="kokoro-82m", metadata_extra={"text": "One"}
    )
    narration_two = seed_asset(
        project["id"], "speech", model="kokoro-82m", metadata_extra={"text": "Two"}
    )
    music = seed_asset(project["id"], "audio", model="ace-step-1.5")
    sfx = seed_asset(project["id"], "sfx", model="moss-sfx-2.0")

    job = render(
        client,
        project["id"],
        image_asset_ids=images,
        narration_asset_ids=[narration_two, narration_one],
        music_asset_ids=[music],
        sfx_asset_ids=[sfx],
        image_duration_s=2.0,
    )
    assert job["status"] == "succeeded"
    assert job["progress"] == 100
    assert job["stage"] == "done"
    assert job["stages"] == ["queued", "composing", "encoding", "done"]
    assert job["video"]["ffmpeg_source"] == "OPENMUSIC_FFMPEG_PATH"
    assert job["video"]["ffmpeg_detected_path"].endswith("ffmpeg.bat")
    assert job["video"]["ducking"] is True
    assert job["video"]["ducking_applied"] is True
    assert job["video"]["loudness_applied"] is False
    assert job["video"]["loudness_skipped_reason"] == "timeline < 3 s"
    assert job["video"]["timeline_s"] == 2.0

    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    assert asset["kind"] == "video"
    assert asset["mime"] == "video/mp4"
    assert Path(asset["path"]).is_relative_to(
        main.data_dir()
        / "projects"
        / project["id"]
        / "video"
        / "renders"
        / job["job_id"]
    )
    assert Path(asset["path"]).suffix == ".mp4"
    assert Path(asset["path"]).is_file()

    args = shim_for(tmp_path).last_call()
    image_inputs = [
        args[index + 1] for index, value in enumerate(args) if value == "-i"
    ]
    assert image_inputs[:3] == [
        client.get(f"/api/assets/{image}").json()["path"] for image in images
    ]
    assert image_inputs[3:5] == [
        client.get(f"/api/assets/{narration_two}").json()["path"],
        client.get(f"/api/assets/{narration_one}").json()["path"],
    ]
    assert image_inputs[5] == client.get(f"/api/assets/{music}").json()["path"]
    assert image_inputs[6] == client.get(f"/api/assets/{sfx}").json()["path"]
    filter_graph = args[args.index("-filter_complex") + 1]
    assert "[v0][v1][v2]concat=n=3:v=1:a=0[v]" in filter_graph
    assert "sidechaincompress=threshold=0.05:ratio=8" in filter_graph
    assert "apad=whole_dur=2" in filter_graph
    assert "atrim=0:2" in filter_graph
    assert "loudnorm" not in filter_graph
    timeline_flags = [
        args[index + 1] for index, value in enumerate(args) if value == "-t"
    ]
    assert timeline_flags == ["2", "2", "2", "2"]
    assert "-y" in args
    assert args[-1].endswith(".mp4.part")
    assert "video" + os.sep + "renders" in args[-1]
    for arg in args:
        assert "&&" not in arg and "||" not in arg
        assert "`" not in arg


def test_render_without_audio_or_filters(client, tmp_path):
    project = make_project(client)
    images = upload_images(client, project["id"], count=2)
    job = render(
        client,
        project["id"],
        image_asset_ids=images,
        image_duration_s=2.5,
        duck_music=False,
        normalize_loudness=False,
    )
    assert job["video"]["ducking_applied"] is False
    assert job["video"]["loudness_applied"] is False
    assert job["video"]["timeline_s"] == 5.0
    assert job["video"]["duration_source"] == "slideshow"
    args = shim_for(tmp_path).last_call()
    filter_graph = args[args.index("-filter_complex") + 1]
    assert "sidechaincompress" not in filter_graph
    assert "loudnorm" not in filter_graph
    assert "-map" in args
    maps = [args[index + 1] for index, value in enumerate(args) if value == "-map"]
    assert maps == ["[v]"]


def test_footage_render_loops_to_audio_timeline(client, tmp_path):
    project = make_project(client)
    footage = upload_footage(
        client, project["id"], payload=WEBM, mime="video/webm", name="clip.webm"
    )
    narration = seed_asset(
        project["id"],
        "speech",
        model="kokoro-82m",
        seconds=3.0,
        metadata_extra={"text": "Narration"},
    )
    job = render(
        client,
        project["id"],
        footage_asset_id=footage["id"],
        narration_asset_ids=[narration],
    )
    assert job["video"]["timeline_s"] == 3.0
    assert job["video"]["duration_source"] == "audio_timeline"
    args = shim_for(tmp_path).last_call()
    assert "-stream_loop" in args and "-1" in args
    assert "-loop" not in args
    timeline_flags = [
        args[index + 1] for index, value in enumerate(args) if value == "-t"
    ]
    assert timeline_flags == ["3"]
    filter_graph = args[args.index("-filter_complex") + 1]
    assert filter_graph.startswith("[0:v]scale=1280:720")
    assert "concat" not in filter_graph


def test_build_video_ffmpeg_args_exact_list(tmp_path):
    image = tmp_path / "image.png"
    narration = tmp_path / "narration.wav"
    music = tmp_path / "music.wav"
    output = tmp_path / "renders" / "render.mp4.part"
    plan = video_assembly.build_video_ffmpeg_args(
        image_paths=[image],
        image_durations=[5.0],
        footage_path=None,
        narration_paths=[narration],
        music_paths=[music],
        sfx_paths=[],
        timeline_s=5.0,
        resolution="1280x720",
        fps=24,
        duck_music=True,
        normalize_loudness=True,
        output_path=output,
    )
    visual = (
        "scale=1280:720:force_original_aspect_ratio=decrease,"
        "pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps=24,"
        "format=yuv420p"
    )
    audio = "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"
    graph = (
        f"[0:v]{visual}[v0];"
        f"[1:a]{audio}[a1];"
        f"[2:a]{audio}[a2];"
        "[a1]anull[narration];"
        "[a2]anull[music];"
        "[narration]asplit=2[voice_mix][voice_key];"
        "[voice_key]apad=whole_dur=5[voice_key_pad];"
        "[voice_key_pad]atrim=0:5[voice_key_timed];"
        "[music]apad=whole_dur=5,atrim=0:5[music_timed];"
        "[music_timed][voice_key_timed]sidechaincompress="
        "threshold=0.05:ratio=8:attack=20:release=500[music_ducked];"
        "[voice_mix][music_ducked]amix=inputs=2:duration=longest:normalize=0[premix];"
        "[premix]atrim=0:5[premix_timed];"
        "[premix_timed]loudnorm=I=-16:TP=-1.5:LRA=11[mix]"
    )
    assert plan.args == [
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-nostats",
        "-loop",
        "1",
        "-framerate",
        "24",
        "-t",
        "5",
        "-i",
        str(image),
        "-i",
        str(narration),
        "-i",
        str(music),
        "-filter_complex",
        graph,
        "-map",
        "[v0]",
        "-map",
        "[mix]",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        "-t",
        "5",
        "-f",
        "mp4",
        "-y",
        str(output),
    ]
    assert plan.ducking_applied is True
    assert plan.loudness_applied is True
    assert plan.loudness_skipped_reason is None
    assert plan.visual_source == "images"
    assert plan.timeline_s == 5.0

    short = video_assembly.build_video_ffmpeg_args(
        image_paths=[image],
        image_durations=[2.0],
        footage_path=None,
        narration_paths=[narration],
        music_paths=[],
        sfx_paths=[],
        timeline_s=1.0,
        resolution="1280x720",
        fps=24,
        duck_music=True,
        normalize_loudness=True,
        output_path=output,
    )
    assert short.loudness_applied is False
    assert short.loudness_skipped_reason == "timeline < 3 s"
    assert "loudnorm" not in short.filter_complex
    assert "[premix]atrim=0:1" not in short.filter_complex
    assert "atrim=0:1" in short.filter_complex

    duck_repro = video_assembly.build_video_ffmpeg_args(
        image_paths=[image],
        image_durations=[4.0],
        footage_path=None,
        narration_paths=[narration],
        music_paths=[music],
        sfx_paths=[],
        timeline_s=4.0,
        resolution="1280x720",
        fps=24,
        duck_music=True,
        normalize_loudness=True,
        output_path=output,
    )
    assert "[voice_key]apad=whole_dur=4[voice_key_pad]" in duck_repro.filter_complex
    assert "[voice_key_pad]atrim=0:4[voice_key_timed]" in duck_repro.filter_complex
    assert "[music]apad=whole_dur=4,atrim=0:4[music_timed]" in duck_repro.filter_complex
    assert "[premix]atrim=0:4[premix_timed]" in duck_repro.filter_complex

    no_audio = video_assembly.build_video_ffmpeg_args(
        image_paths=[image],
        image_durations=[5.0],
        footage_path=None,
        narration_paths=[],
        music_paths=[],
        sfx_paths=[],
        timeline_s=5.0,
        resolution="1280x720",
        fps=24,
        duck_music=True,
        normalize_loudness=True,
        output_path=output,
    )
    assert no_audio.ducking_applied is False
    assert no_audio.loudness_applied is False
    assert no_audio.args.count("-map") == 1
    assert "-filter_complex" in no_audio.args
    assert "sidechaincompress" not in no_audio.filter_complex
    assert "loudnorm" not in no_audio.filter_complex


def test_provenance_all_assets_models_and_article_50(client):
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    speech = seed_asset(
        project["id"],
        "speech",
        model="kokoro-82m",
        metadata_extra={"voice": "mock-narrator", "text": "Hello world."},
    )
    music = seed_asset(project["id"], "audio", model="ace-step-1.5")
    sfx = seed_asset(project["id"], "sfx", model="moss-sfx-2.0")
    job = render(
        client,
        project["id"],
        image_asset_ids=[image_id],
        narration_asset_ids=[speech],
        music_asset_ids=[music],
        sfx_asset_ids=[sfx],
    )
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    sidecar_path = Path(asset["path"]).with_suffix(".json")
    provenance = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert provenance["kind"] == "video"
    assert provenance["ai_generated"] is True
    assert provenance["speech_contributed"] is True
    assert provenance["article_50_disclosure"] == main.SPEECH_ARTICLE_50_DISCLOSURE
    assert [entry["asset_id"] for entry in provenance["assets"]] == [
        image_id,
        speech,
        music,
        sfx,
    ]
    assert [entry["role"] for entry in provenance["assets"]] == [
        "visual",
        "narration",
        "music",
        "sfx",
    ]
    assert [entry["kind"] for entry in provenance["assets"]] == [
        "image",
        "speech",
        "audio",
        "sfx",
    ]
    assert provenance["assets"][0]["backend"] == "upload"
    assert provenance["assets"][0]["mock"] is False
    assert all(entry["mock"] is True for entry in provenance["assets"][1:])
    assert provenance["video"]["ffmpeg_detected_path"].endswith("ffmpeg.bat")
    assert provenance["video"]["ducking"] is True
    assert provenance["video"]["loudness"] is False
    assert provenance["video"]["loudness_skipped_reason"] == "timeline < 3 s"
    assert provenance["video"]["resolution"] == "1280x720"
    assert provenance["video"]["fps"] == 24
    assert provenance["video"]["visual_source"] == "images"
    models = {model["id"]: model for model in provenance["models"]}
    assert set(models) == {"ace-step-1.5", "kokoro-82m", "moss-sfx-2.0"}
    assert models["kokoro-82m"]["license"] == "Apache-2.0"
    assert models["ace-step-1.5"]["license"] == "MIT"
    assert models["moss-sfx-2.0"]["weights_license"] == "Apache-2.0"
    assert any("user-provided" in note for note in provenance["notes"])
    assert any("No visual-content claims" in note for note in provenance["notes"])

    notice = (Path(asset["path"]).parent / "NOTICE.txt").read_text(encoding="utf-8")
    assert "Kokoro-82M (kokoro-82m)" in notice
    assert "ACE-Step 1.5 (ace-step-1.5)" in notice
    assert "MOSS-SoundEffect 2.0 (moss-sfx-2.0)" in notice
    assert "EU AI Act Article 50 disclosure" in notice
    assert main.SPEECH_ARTICLE_50_DISCLOSURE in notice
    assert "user-provided" in notice
    assert "Video composition" in notice


def test_notice_without_speech_omits_article_50(client):
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    music = seed_asset(project["id"], "audio", model="ace-step-1.5")
    job = render(
        client,
        project["id"],
        image_asset_ids=[image_id],
        music_asset_ids=[music],
    )
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    provenance = json.loads(
        Path(asset["path"]).with_suffix(".json").read_text(encoding="utf-8")
    )
    assert provenance["speech_contributed"] is False
    assert provenance["article_50_disclosure"] is None
    notice = (Path(asset["path"]).parent / "NOTICE.txt").read_text(encoding="utf-8")
    assert "Article 50" not in notice
    assert "ACE-Step 1.5" in notice


def test_job_lifecycle_progress_and_single_slot(client, tmp_path, monkeypatch):
    install_video_shim(tmp_path, monkeypatch, seconds=0.5)
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    first = compose(
        client, {"project_id": project["id"], "image_asset_ids": [image_id]}
    )
    second = compose(
        client, {"project_id": project["id"], "image_asset_ids": [image_id]}
    )
    assert first.status_code == 201 and second.status_code == 201
    first_id, second_id = first.json()["job_id"], second.json()["job_id"]

    saw_progress = False
    saw_encoding = False
    saw_queued_while_first_running = False
    for _ in range(200):
        first_job = client.get(f"/api/video/jobs/{first_id}").json()
        second_job = client.get(f"/api/video/jobs/{second_id}").json()
        if first_job["stage"] == "encoding":
            saw_encoding = True
        if 10 < first_job["progress"] < 100:
            saw_progress = True
        if first_job["status"] == "running" and second_job["status"] == "queued":
            saw_queued_while_first_running = True
        if first_job["status"] == "succeeded":
            break
        time.sleep(0.02)
    assert saw_encoding
    assert saw_progress
    assert saw_queued_while_first_running
    first_job = wait_job(client, first_id)
    second_job = wait_job(client, second_id)
    assert first_job["status"] == "succeeded"
    assert second_job["status"] == "succeeded"
    assert second_job["stages"] == ["queued", "composing", "encoding", "done"]
    with main.Session(main.app.state.engine) as session:
        first_row = session.get(main.VideoJob, first_id)
        second_row = session.get(main.VideoJob, second_id)
        assert first_row is not None and second_row is not None
        assert first_row.completed_at is not None
        assert second_row.started_at is not None
        assert first_row.completed_at < second_row.started_at


def test_cancel_kills_child_reaps_and_sweeps_part(client, tmp_path, monkeypatch):
    shim = install_video_shim(tmp_path, monkeypatch, linger=True)
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    response = compose(
        client, {"project_id": project["id"], "image_asset_ids": [image_id]}
    )
    assert response.status_code == 201, response.text
    job_id = response.json()["job_id"]
    for _ in range(300):
        if shim.marker.is_file() and shim.heartbeat.is_file():
            break
        time.sleep(0.01)
    assert shim.marker.is_file(), "shim child never started"
    running = client.get(f"/api/video/jobs/{job_id}").json()
    assert running["status"] in {"running", "queued"}
    part = (
        main.data_dir()
        / "projects"
        / project["id"]
        / "video"
        / "renders"
        / job_id
        / f"{job_id}.mp4.part"
    )
    assert part.is_file()

    cancelled = client.post(f"/api/video/jobs/{job_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json() == {"cancelling": True}
    job = client.get(f"/api/video/jobs/{job_id}").json()
    assert job["status"] == "cancelled"
    assert job["stage"] == "cancelled"
    assert job["error"] == "Video render was cancelled"
    assert isinstance(job["video"]["child_pid"], int)
    assert job["video"]["child_returncode"] is not None
    assert not part.exists()
    assert not part.parent.exists()
    assert client.post(f"/api/video/jobs/{job_id}/cancel").json() == {"cancelling": False}
    assert client.post("/api/video/jobs/missing/cancel").status_code == 404

    size_before = shim.heartbeat.stat().st_size
    time.sleep(0.4)
    assert shim.heartbeat.stat().st_size == size_before, "FFmpeg child was not killed"


def test_cancel_queued_job_does_not_disturb_running_job(client, tmp_path, monkeypatch):
    install_video_shim(tmp_path, monkeypatch, seconds=0.4)
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    first = compose(
        client, {"project_id": project["id"], "image_asset_ids": [image_id]}
    )
    second = compose(
        client, {"project_id": project["id"], "image_asset_ids": [image_id]}
    )
    first_id = first.json()["job_id"]
    second_id = second.json()["job_id"]
    for _ in range(300):
        if client.get(f"/api/video/jobs/{first_id}").json()["status"] == "running":
            break
        time.sleep(0.01)
    assert client.get(f"/api/video/jobs/{second_id}").json()["status"] == "queued"
    cancelled = client.post(f"/api/video/jobs/{second_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json() == {"cancelling": True}
    second_job = client.get(f"/api/video/jobs/{second_id}").json()
    assert second_job["status"] == "cancelled"
    assert second_job["asset_id"] is None
    assert wait_job(client, first_id)["status"] == "succeeded"


def test_compose_and_cancel_are_same_origin(client):
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    foreign = {"Origin": "http://evil.example"}
    response = client.post(
        "/api/video",
        json={"project_id": project["id"], "image_asset_ids": [image_id]},
        headers=foreign,
    )
    assert response.status_code == 403
    with main.Session(main.app.state.engine) as session:
        job = main.VideoJob(
            project_id=project["id"],
            title="Queued",
            request_json=json.dumps(
                {"project_id": project["id"], "image_asset_ids": [image_id]}
            ),
            status="failed",
            ffmpeg_path="ffmpeg",
            ffmpeg_source="PATH",
        )
        session.add(job)
        session.commit()
        session.refresh(job)
        job_id = job.id
    assert (
        client.post(f"/api/video/jobs/{job_id}/cancel", headers=foreign).status_code
        == 403
    )


def test_render_failure_marks_failed_and_leaves_no_asset(client, tmp_path, monkeypatch):
    install_video_shim(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENMUSIC_VIDEO_SHIM_FAIL", "1")
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    response = compose(
        client, {"project_id": project["id"], "image_asset_ids": [image_id]}
    )
    assert response.status_code == 201, response.text
    job = wait_job(client, response.json()["job_id"], statuses=("failed",))
    assert "FFmpeg render failed (exit 1)" in job["error"]
    assert "shim exploded" in job["error"]
    assert job["asset_id"] is None
    render_dir = (
        main.data_dir()
        / "projects"
        / project["id"]
        / "video"
        / "renders"
        / job["job_id"]
    )
    assert not render_dir.exists()
    assert client.get(f"/api/assets/{job['job_id']}").status_code == 404


def test_render_timeout_kills_child_and_fails_honestly(client, tmp_path, monkeypatch):
    shim = install_video_shim(tmp_path, monkeypatch, linger=True)
    monkeypatch.setattr(main, "VIDEO_RENDER_TIMEOUT_S", 0.3)
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    response = compose(
        client, {"project_id": project["id"], "image_asset_ids": [image_id]}
    )
    assert response.status_code == 201, response.text
    job = wait_job(client, response.json()["job_id"], statuses=("failed",))
    assert "20-minute" in job["error"]
    assert job["video"]["child_returncode"] is not None
    render_dir = (
        main.data_dir()
        / "projects"
        / project["id"]
        / "video"
        / "renders"
        / job["job_id"]
    )
    assert not render_dir.exists()
    size_before = shim.heartbeat.stat().st_size
    time.sleep(0.4)
    assert shim.heartbeat.stat().st_size == size_before


def test_restart_sweep_marks_interrupted_and_keeps_succeeded(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENMUSIC_MUSIC_BACKEND", "mock")
    install_video_shim(tmp_path, monkeypatch)
    with TestClient(main.app) as first:
        project = make_project(first)
        image_id = upload_images(first, project["id"])[0]
        succeeded = render(first, project["id"], image_asset_ids=[image_id])
        asset = first.get(f"/api/assets/{succeeded['asset_id']}").json()
        assert Path(asset["path"]).is_file()

        with main.Session(main.app.state.engine) as session:
            interrupted = main.VideoJob(
                project_id=project["id"],
                title="Interrupted",
                request_json=json.dumps(
                    {"project_id": project["id"], "image_asset_ids": [image_id]}
                ),
                status="running",
                stage="encoding",
                progress=42,
                stages_json=json.dumps(["queued", "composing", "encoding"]),
                ffmpeg_path="ffmpeg",
                ffmpeg_source="PATH",
            )
            session.add(interrupted)
            session.commit()
            session.refresh(interrupted)
            interrupted_id = interrupted.id
        part = (
            main.data_dir()
            / "projects"
            / project["id"]
            / "video"
            / "renders"
            / interrupted_id
            / f"{interrupted_id}.mp4.part"
        )
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"ORPHAN")

    with TestClient(main.app) as second:
        failed = second.get(f"/api/video/jobs/{interrupted_id}").json()
        assert failed["status"] == "failed"
        assert failed["stage"] == "failed"
        assert failed["error"] == "Application stopped before video render completed"
        assert failed["stages"] == ["queued", "failed"]
        assert not part.exists()

        still_there = second.get(f"/api/video/jobs/{succeeded['job_id']}").json()
        assert still_there["status"] == "succeeded"
        assert second.get(f"/api/assets/{succeeded['asset_id']}").status_code == 200
        assert Path(asset["path"]).is_file()


def test_mp4_export_passthrough_provenance_and_422_paths(client):
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    speech = seed_asset(project["id"], "speech", model="kokoro-82m")
    job = render(
        client,
        project["id"],
        image_asset_ids=[image_id],
        narration_asset_ids=[speech],
    )
    render_asset = client.get(f"/api/assets/{job['asset_id']}").json()
    source_bytes = Path(render_asset["path"]).read_bytes()

    response = client.post(
        "/api/exports", json={"asset_id": job["asset_id"], "format": "mp4"}
    )
    assert response.status_code == 200, response.text
    export_id = response.json()["export_id"]
    exported = client.get(f"/api/assets/{export_id}").json()
    assert exported["kind"] == "export"
    assert exported["mime"] == "video/mp4"
    assert Path(exported["path"]).suffix == ".mp4"
    assert Path(exported["path"]).read_bytes() == source_bytes
    provenance = json.loads(
        Path(exported["path"]).with_suffix(".json").read_text(encoding="utf-8")
    )
    assert provenance["export"]["source_asset_id"] == job["asset_id"]
    assert provenance["export"]["passthrough"] is True
    assert provenance["video"]["ducking"] is False
    assert provenance["video"]["ducking_requested"] is True
    assert len(provenance["assets"]) == 2
    notice = (Path(exported["path"]).parent / "NOTICE.txt").read_text(encoding="utf-8")
    assert main.SPEECH_ARTICLE_50_DISCLOSURE in notice
    assert "Kokoro-82M" in notice

    download = client.get(f"/api/exports/{export_id}/file")
    assert download.status_code == 200
    assert download.content == source_bytes
    assert download.headers["content-type"].startswith("video/mp4")

    assert (
        client.post(
            "/api/exports", json={"asset_id": "missing", "format": "mp4"}
        ).status_code
        == 404
    )
    audio = seed_asset(project["id"], "audio", model="ace-step-1.5")
    assert (
        client.post(
            "/api/exports", json={"asset_id": audio, "format": "mp4"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/exports", json={"asset_id": job["asset_id"], "format": "wav"}
        ).status_code
        == 422
    )


def test_project_delete_cleans_video_assets_and_folder(client):
    project = make_project(client)
    image_id = upload_images(client, project["id"])[0]
    job = render(client, project["id"], image_asset_ids=[image_id])
    asset = client.get(f"/api/assets/{job['asset_id']}").json()
    folder = Path(asset["path"]).parent
    assert folder.is_dir()
    response = client.delete(f"/api/projects/{project['id']}")
    assert response.status_code == 200
    assert not folder.exists()
    assert not (
        main.data_dir() / "projects" / project["id"] / "video"
    ).exists()
    assert client.get(f"/api/assets/{job['asset_id']}").status_code == 404
    assert client.get(f"/api/video/jobs/{job['job_id']}").status_code == 404
