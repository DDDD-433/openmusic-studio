import asyncio
import io
import json
import wave
from email.parser import BytesParser
from email.policy import default as email_policy
from pathlib import Path

import httpx
import pytest

from openmusic.backends.acestep import AcestepBackend, _looks_like_missing_task, _payload
from openmusic.backends.base import MusicRequest


def wav_bytes():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00" * 8000)
    return buf.getvalue()


def form_value(value):
    """Match how httpx encodes form values (booleans become true/false)."""
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def multipart_form(request):
    """Parse an httpx multipart request into scalar fields and file parts."""
    content_type = request.headers["content-type"]
    assert content_type.startswith("multipart/form-data; boundary=")
    raw = (
        b"Content-Type: "
        + content_type.encode("ascii")
        + b"\r\nMIME-Version: 1.0\r\n\r\n"
        + request.content
    )
    message = BytesParser(policy=email_policy).parsebytes(raw)
    fields = {}
    files = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        assert isinstance(name, str) and name
        payload = part.get_payload(decode=True) or b""
        filename = part.get_filename()
        if filename is None:
            fields[name] = payload.decode(part.get_content_charset() or "utf-8")
        else:
            files[name] = (filename, part.get_content_type(), payload)
    return fields, files


def test_generation_success_and_mapping(tmp_path):
    requests = []
    progress = []
    count = 0

    def handler(request):
        nonlocal count
        requests.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"code": 200, "data": {"status": "ok"}})
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "task"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(200, json={"code": 200, "data": {"avg_job_seconds": 10}})
        if request.url.path == "/query_result":
            count += 1
            result = (
                {"status": 0}
                if count == 1
                else {
                    "status": 1,
                    "result": json.dumps(
                        [
                            {
                                "file": "/v1/audio?path=%2Ftmp%2Fa.wav",
                                "seed_value": "42",
                                "metas": {"bpm": 110},
                                "dit_model": "acestep-v15-turbo",
                            },
                            {
                                "file": "/v1/audio?path=%2Ftmp%2Fb.wav",
                                "seed_value": "43",
                                "metas": {"bpm": 110},
                                "dit_model": "acestep-v15-turbo",
                            },
                        ]
                    ),
                }
            )
            return httpx.Response(200, json={"code": 200, "data": [result]})
        if request.url.path == "/v1/audio":
            assert request.url.params["path"] in ("/tmp/a.wav", "/tmp/b.wav")
            return httpx.Response(200, content=wav_bytes())
        raise AssertionError(request.url)

    async def run():
        backend = AcestepBackend(
            tmp_path / "output.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )
        assert await backend.is_available()

        async def on_progress(value, stage):
            progress.append((value, stage))

        result = await backend.generate(
            MusicRequest(
                prompt="warm",
                lyrics="words",
                duration_s=10,
                bpm=110,
                key="C Major",
                seed=42,
                variants=2,
                thinking=True,
                model="acestep-v15-turbo",
            ),
            on_progress,
        )
        assert result.seed == 42
        assert result.duration_s == 1 and result.sample_rate == 8000
        assert result.metadata == {
            "seed_value": "42",
            "metas": {"bpm": 110},
            "dit_model": "acestep-v15-turbo",
        }
        assert Path(result.output_path) == tmp_path / "output.wav"
        assert Path(result.output_path).read_bytes() == wav_bytes()
        assert len(result.variants) == 2
        assert [variant.seed for variant in result.variants] == [42, 43]
        assert [Path(variant.output_path).name for variant in result.variants] == [
            "output.wav",
            "output.variant-1.wav",
        ]
        assert result.variants[1].metadata["seed_value"] == "43"
        assert Path(result.variants[1].output_path).read_bytes() == wav_bytes()

    asyncio.run(run())
    release = next(request for request in requests if request.url.path == "/release_task")
    body = json.loads(release.content)
    assert body == {
        "prompt": "warm",
        "lyrics": "words",
        "audio_duration": 10,
        "audio_format": "wav",
        "batch_size": 2,
        "task_type": "text2music",
        "bpm": 110,
        "key_scale": "C Major",
        "seed": 42,
        "use_random_seed": False,
        "thinking": True,
        "model": "acestep-v15-turbo",
    }
    assert [s for _, s in progress] == ["queued", "running", "downloading", "done"]
    assert all(n < 100 for n, s in progress if s != "done")
    query = [request for request in requests if request.url.path == "/query_result"]
    assert json.loads(query[0].content) == {"task_id_list": ["task"]}


def test_task_mapping_and_validation():
    instrumental = _payload(MusicRequest(prompt="x", task="instrumental", lyrics="ignore"))
    assert instrumental["task_type"] == "text2music" and instrumental["lyrics"] == "[Instrumental]"
    cover = _payload(
        MusicRequest(
            prompt="x",
            task="cover",
            reference_audio_path="ref.wav",
            audio_cover_strength=0.3,
            thinking=True,
        )
    )
    assert cover["task_type"] == "cover" and cover["src_audio_path"] == "ref.wav"
    assert cover["audio_cover_strength"] == 0.3 and "thinking" not in cover
    repaint = _payload(
        MusicRequest(
            prompt="x",
            task="repaint",
            reference_audio_path="ref.wav",
            repaint_start_s=1,
            repaint_end_s=-1,
        )
    )
    assert (
        repaint["task_type"],
        repaint["repainting_start"],
        repaint["repainting_end"],
        repaint["chunk_mask_mode"],
    ) == ("repaint", 1, -1, "explicit")
    assert repaint["src_audio_path"] == "ref.wav"
    extend = _payload(
        MusicRequest(
            prompt="continue",
            task="extend",
            reference_audio_path="ref.wav",
            model="acestep-v15-base",
        )
    )
    assert extend["task_type"] == "complete" and extend["instruction"] == "continue"
    assert extend["src_audio_path"] == "ref.wav"
    with pytest.raises(ValueError, match="base model"):
        _payload(
            MusicRequest(
                prompt="x", task="extend", reference_audio_path="ref.wav", model="acestep-v15-turbo"
            )
        )
    with pytest.raises(ValueError, match="reference"):
        _payload(MusicRequest(prompt="x", task="cover"))


def test_failure_and_invalid_url(tmp_path):
    def handler(request):
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"data": {"task_id": "x"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        return httpx.Response(200, json={"data": [{"status": 2, "error": "GPU failed"}]})

    async def run():
        backend = AcestepBackend(
            tmp_path / "a.wav", "http://localhost:8001", transport=httpx.MockTransport(handler)
        )

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError, match="GPU failed"):
            await backend.generate(MusicRequest(prompt="x"), progress)

    asyncio.run(run())
    for url in ("https://example.com", "http://127.0.0.1.evil.com", "http://localhost:8001/path"):
        with pytest.raises(ValueError, match="loopback"):
            AcestepBackend(tmp_path / "a.wav", url)


def test_external_audio_url_rejected(tmp_path):
    def handler(request):
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"data": {"task_id": "x"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "status": 1,
                            "result": json.dumps([{"file": "http://example.com/v1/audio?path=x"}]),
                        }
                    ]
                },
            )
        raise AssertionError("Must not fetch remote audio")

    async def run():
        backend = AcestepBackend(
            tmp_path / "a.wav", "http://localhost:8001", transport=httpx.MockTransport(handler)
        )

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError, match="outside"):
            await backend.generate(MusicRequest(prompt="x"), progress)

    asyncio.run(run())


def test_cancel_stops_polling(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"data": {"task_id": "x"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        return httpx.Response(200, json={"data": [{"status": 0}]})

    async def run():
        backend = AcestepBackend(
            tmp_path / "a.wav",
            "http://localhost:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=10,
        )

        async def progress(value, stage):
            if stage == "running":
                await backend.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(backend.generate(MusicRequest(prompt="x"), progress), timeout=1)

    asyncio.run(run())
    assert calls.count("/query_result") == 1
    assert not (tmp_path / "a.wav").exists()


def test_unavailable_health_and_bad_audio(tmp_path):
    def handler(request):
        if request.url.path == "/health":
            raise httpx.ConnectError("connection refused", request=request)
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"data": {"task_id": "x"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "status": 1,
                            "result": json.dumps([{"file": "/v1/audio?path=%2Ftmp%2Fx.wav"}]),
                        }
                    ]
                },
            )
        if request.url.path == "/v1/audio":
            return httpx.Response(200, content=b"not wav")
        raise AssertionError(request.url)

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav", "http://localhost:8001", transport=httpx.MockTransport(handler)
        )
        assert not await backend.is_available()

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError, match="invalid WAV"):
            await backend.generate(MusicRequest(prompt="x"), progress)

    asyncio.run(run())
    assert not (tmp_path / "out.wav").exists()


def test_missing_task_shape_detection():
    missing = {"task_id": "task", "result": "[]", "status": 0}
    assert _looks_like_missing_task(missing, "task")
    assert _looks_like_missing_task({"result": "[]", "status": 0}, "task")
    assert not _looks_like_missing_task({**missing, "task_id": "other"}, "task")
    assert not _looks_like_missing_task({**missing, "status": 1}, "task")
    assert not _looks_like_missing_task({**missing, "result": []}, "task")
    for field in ("create_time", "progress_text", "queue_position", "progress", "started_at"):
        assert not _looks_like_missing_task({**missing, field: None}, "task")


@pytest.mark.parametrize("include_task_id", [True, False])
def test_evicted_task_fails_after_bounded_polls(tmp_path, include_task_id):
    output = tmp_path / "out.wav"
    output.write_bytes(b"stale partial output")
    queries = []

    def missing_payload():
        payload = {"result": "[]", "status": 0}
        if include_task_id:
            payload["task_id"] = "evicted"
        return payload

    def handler(request):
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "evicted"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            queries.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 200, "data": [missing_payload()]})
        raise AssertionError(request.url)

    async def run():
        backend = AcestepBackend(
            output,
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError) as excinfo:
            await backend.generate(MusicRequest(prompt="x"), progress)
        assert str(excinfo.value) == (
            "ACE-Step no longer recognizes task 'evicted'; "
            "it may have been evicted after a restart. Stop and retry."
        )

    asyncio.run(run())
    assert queries == [{"task_id_list": ["evicted"]}] * 3
    assert not output.exists()


def test_queued_task_with_progress_fields_still_succeeds(tmp_path):
    queries = 0

    def handler(request):
        nonlocal queries
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "task"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            queries += 1
            if queries <= 4:
                queued = {
                    "task_id": "task",
                    "result": json.dumps([{"create_time": 1700000000, "status": 0}]),
                    "status": 0,
                    "progress_text": "Queue position 1",
                }
                return httpx.Response(200, json={"code": 200, "data": [queued]})
            result = [{"file": "/v1/audio?path=%2Ftmp%2Fa.wav", "dit_model": "acestep-v15-turbo"}]
            return httpx.Response(
                200,
                json={"code": 200, "data": [{"task_id": "task", "status": 1,
                                             "result": json.dumps(result)}]},
            )
        if request.url.path == "/v1/audio":
            return httpx.Response(200, content=wav_bytes())
        raise AssertionError(request.url)

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        return await backend.generate(MusicRequest(prompt="x"), progress)

    result = asyncio.run(run())
    assert queries == 5
    assert result.duration_s == 1
    assert (tmp_path / "out.wav").exists()


def test_non_consecutive_missing_responses_reset_counter(tmp_path):
    responses = [
        {"result": "[]", "status": 0},
        {"result": "[]", "status": 0},
        {
            "task_id": "task",
            "result": json.dumps([{"create_time": 1700000000, "status": 0}]),
            "status": 0,
            "progress_text": "running",
        },
        {"result": "[]", "status": 0},
        {"result": "[]", "status": 0},
        {
            "task_id": "task",
            "status": 1,
            "result": json.dumps([{"file": "/v1/audio?path=%2Ftmp%2Fa.wav"}]),
        },
    ]

    def handler(request):
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "task"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            return httpx.Response(200, json={"code": 200, "data": [responses.pop(0)]})
        if request.url.path == "/v1/audio":
            return httpx.Response(200, content=wav_bytes())
        raise AssertionError(request.url)

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        return await backend.generate(MusicRequest(prompt="x"), progress)

    assert asyncio.run(run()).duration_s == 1
    assert not responses
    assert (tmp_path / "out.wav").exists()


def test_poll_deadline_fails_with_clear_error(tmp_path):
    queries = 0

    def handler(request):
        nonlocal queries
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "slow"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            queries += 1
            running = {
                "task_id": "slow",
                "result": json.dumps([{"create_time": 1700000000, "status": 0}]),
                "status": 0,
                "progress_text": "Still running",
            }
            return httpx.Response(200, json={"code": 200, "data": [running]})
        raise AssertionError(request.url)

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
            poll_timeout_s=0.0,
        )

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError, match="exceeded the 0 second poll deadline"):
            await backend.generate(MusicRequest(prompt="x"), progress)

    asyncio.run(run())
    assert queries == 1
    assert not (tmp_path / "out.wav").exists()


_ABSENT = object()


def model_result_handler(dit_model, calls):
    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "task"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            entry = {"file": "/v1/audio?path=%2Ftmp%2Fa.wav", "seed_value": "5151"}
            if dit_model is not _ABSENT:
                entry["dit_model"] = dit_model
            return httpx.Response(
                200,
                json={"code": 200, "data": [{"status": 1, "result": json.dumps([entry])}]},
            )
        if request.url.path == "/v1/audio":
            return httpx.Response(200, content=wav_bytes())
        raise AssertionError(request.url)

    return handler


def model_backend(tmp_path, dit_model, calls):
    return AcestepBackend(
        tmp_path / "out.wav",
        "http://127.0.0.1:8001",
        transport=httpx.MockTransport(model_result_handler(dit_model, calls)),
        poll_interval=0,
    )


async def generate(backend, request):
    async def progress(value, stage):
        pass

    return await backend.generate(request, progress)


def test_requested_xl_served_by_turbo_fails_without_output(tmp_path):
    output = tmp_path / "out.wav"
    output.write_bytes(b"stale partial output")
    calls = []
    backend = model_backend(tmp_path, "acestep-v15-turbo", calls)

    with pytest.raises(
        RuntimeError,
        match="ACE-Step used model 'acestep-v15-turbo' "
        "instead of requested 'acestep-v15-xl-turbo'",
    ):
        asyncio.run(
            generate(backend, MusicRequest(prompt="x", model="acestep-v15-xl-turbo"))
        )
    assert not output.exists()
    assert "/v1/audio" not in calls


def test_requested_xl_matched_by_xl_succeeds(tmp_path):
    calls = []
    backend = model_backend(tmp_path, "acestep-v15-xl-turbo", calls)
    result = asyncio.run(
        generate(backend, MusicRequest(prompt="x", model="acestep-v15-xl-turbo"))
    )
    assert result.metadata["dit_model"] == "acestep-v15-xl-turbo"
    assert (tmp_path / "out.wav").exists()


@pytest.mark.parametrize("model", ["acestep-v15-turbo", None])
def test_unrequested_or_matching_turbo_succeeds(tmp_path, model):
    backend = model_backend(tmp_path, "acestep-v15-turbo", [])
    result = asyncio.run(generate(backend, MusicRequest(prompt="x", model=model)))
    assert result.metadata["dit_model"] == "acestep-v15-turbo"
    assert (tmp_path / "out.wav").exists()


def test_requested_model_missing_from_result_fails_without_output(tmp_path):
    calls = []
    backend = model_backend(tmp_path, _ABSENT, calls)

    with pytest.raises(
        RuntimeError,
        match="ACE-Step used model 'unknown' instead of requested 'acestep-v15-xl-turbo'",
    ):
        asyncio.run(
            generate(backend, MusicRequest(prompt="x", model="acestep-v15-xl-turbo"))
        )
    assert not (tmp_path / "out.wav").exists()
    assert "/v1/audio" not in calls


def test_cancellation_interrupts_inflight_request(tmp_path):
    async def handler(request):
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"data": {"task_id": "x"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        await asyncio.sleep(10)
        raise AssertionError("in-flight request was not cancelled")

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav", "http://localhost:8001", transport=httpx.MockTransport(handler)
        )

        async def progress(value, stage):
            pass

        task = asyncio.create_task(backend.generate(MusicRequest(prompt="x"), progress))
        await asyncio.sleep(0.05)
        await backend.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)

    asyncio.run(run())


def batch_handler(entries, fetched, calls):
    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "task"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": [{"status": 1, "result": json.dumps(entries)}],
                },
            )
        if request.url.path == "/v1/audio":
            fetched.append(request.url.params["path"])
            return httpx.Response(200, content=wav_bytes())
        raise AssertionError(request.url)

    return handler


def test_batch_variant_count_mismatch_fails_cleanly(tmp_path):
    fetched = []
    calls = []
    handler = batch_handler(
        [{"file": "/v1/audio?path=%2Ftmp%2Fa.wav", "dit_model": "acestep-v15-turbo"}],
        fetched,
        calls,
    )

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError, match="returned 1 result"):
            await backend.generate(
                MusicRequest(prompt="x", variants=2, model="acestep-v15-turbo"), progress
            )

    asyncio.run(run())
    assert fetched == []
    assert not (tmp_path / "out.wav").exists()
    assert not (tmp_path / "out.variant-1.wav").exists()


def test_batch_checks_every_entry_dit_model(tmp_path):
    fetched = []
    calls = []
    handler = batch_handler(
        [
            {"file": "/v1/audio?path=%2Ftmp%2Fa.wav", "dit_model": "acestep-v15-xl-turbo"},
            {"file": "/v1/audio?path=%2Ftmp%2Fb.wav", "dit_model": "acestep-v15-turbo"},
        ],
        fetched,
        calls,
    )

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        with pytest.raises(
            RuntimeError,
            match="ACE-Step used model 'acestep-v15-turbo' "
            "instead of requested 'acestep-v15-xl-turbo'",
        ):
            await backend.generate(
                MusicRequest(prompt="x", variants=2, model="acestep-v15-xl-turbo"), progress
            )

    asyncio.run(run())
    assert fetched == []
    assert not list(tmp_path.glob("out*.wav"))


@pytest.mark.parametrize(
    ("second_file", "message"),
    [
        ("http://evil.example/x", "outside the configured local server"),
        (42, "does not contain an audio URL"),
    ],
)
def test_batch_mid_download_failure_discards_partial_files(tmp_path, second_file, message):
    fetched = []
    calls = []
    handler = batch_handler(
        [
            {"file": "/v1/audio?path=%2Ftmp%2Fa.wav", "dit_model": "acestep-v15-turbo"},
            {"file": second_file, "dit_model": "acestep-v15-turbo"},
        ],
        fetched,
        calls,
    )

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError, match=message):
            await backend.generate(
                MusicRequest(prompt="x", variants=2, model="acestep-v15-turbo"), progress
            )

    asyncio.run(run())
    assert fetched == ["/tmp/a.wav"]
    assert not (tmp_path / "out.wav").exists()
    assert not (tmp_path / "out.variant-1.wav").exists()


@pytest.mark.parametrize(
    ("task", "extra"),
    [
        ("cover", {"audio_cover_strength": 0.35}),
        ("repaint", {"repaint_start_s": 0.25, "repaint_end_s": 0.75}),
        ("extend", {"model": "acestep-v15-base", "extend_by_s": 2}),
    ],
)
def test_reference_tasks_upload_source_audio_as_multipart(tmp_path, task, extra):
    source = tmp_path / "source.wav"
    source.write_bytes(wav_bytes())
    request = MusicRequest(
        prompt="reference task",
        lyrics="la",
        duration_s=1,
        task=task,
        reference_audio_path=str(source),
        **extra,
    )
    submitted = {}
    requests = []

    def handler(http_request):
        requests.append(http_request)
        if http_request.url.path == "/release_task":
            submitted["fields"], submitted["files"] = multipart_form(http_request)
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "task"}})
        if http_request.url.path == "/v1/stats":
            return httpx.Response(404)
        if http_request.url.path == "/query_result":
            entry = {"file": "/v1/audio?path=%2Ftmp%2Fa.wav"}
            if request.model:
                entry["dit_model"] = request.model
            return httpx.Response(
                200,
                json={"code": 200, "data": [{"status": 1, "result": json.dumps([entry])}]},
            )
        if http_request.url.path == "/v1/audio":
            return httpx.Response(200, content=wav_bytes())
        raise AssertionError(http_request.url)

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        return await backend.generate(request, progress)

    result = asyncio.run(run())
    assert result.duration_s == 1
    assert (tmp_path / "out.wav").exists()

    release = next(item for item in requests if item.url.path == "/release_task")
    assert release.headers["content-type"].startswith("multipart/form-data")
    expected = {
        key: form_value(value)
        for key, value in _payload(request).items()
        if key != "src_audio_path"
    }
    assert submitted["fields"] == expected
    assert "src_audio_path" not in submitted["fields"]
    assert set(submitted["files"]) == {"ctx_audio"}
    filename, content_type, content = submitted["files"]["ctx_audio"]
    assert filename == "reference.wav"
    assert content_type == "audio/wav"
    assert content == wav_bytes()


def test_release_task_rejection_surfaces_upstream_detail(tmp_path):
    source = tmp_path / "source.wav"
    source.write_bytes(wav_bytes())
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/release_task":
            return httpx.Response(
                400, json={"detail": "absolute audio file paths are not allowed"}
            )
        raise AssertionError(request.url)

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError) as excinfo:
            await backend.generate(
                MusicRequest(prompt="x", task="cover", reference_audio_path=str(source)),
                progress,
            )
        return str(excinfo.value)

    message = asyncio.run(run())
    assert calls == ["/release_task"]
    assert "rejected the request" in message
    assert "HTTP 400" in message
    assert "absolute audio file paths are not allowed" in message
    assert "unavailable" not in message
    assert not (tmp_path / "out.wav").exists()


def test_query_result_error_body_is_surfaced(tmp_path):
    def handler(request):
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "task"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            return httpx.Response(503, json={"code": 503, "error": "queue overloaded"})
        raise AssertionError(request.url)

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError) as excinfo:
            await backend.generate(MusicRequest(prompt="x"), progress)
        return str(excinfo.value)

    message = asyncio.run(run())
    assert "HTTP 503" in message
    assert "queue overloaded" in message
    assert "unavailable" not in message
    assert not (tmp_path / "out.wav").exists()


def test_audio_download_error_body_is_surfaced(tmp_path):
    def handler(request):
        if request.url.path == "/release_task":
            return httpx.Response(200, json={"code": 200, "data": {"task_id": "task"}})
        if request.url.path == "/v1/stats":
            return httpx.Response(404)
        if request.url.path == "/query_result":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": [
                        {
                            "status": 1,
                            "result": json.dumps([{"file": "/v1/audio?path=%2Ftmp%2Fa.wav"}]),
                        }
                    ],
                },
            )
        if request.url.path == "/v1/audio":
            return httpx.Response(500, text="audio cache miss")
        raise AssertionError(request.url)

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError) as excinfo:
            await backend.generate(MusicRequest(prompt="x"), progress)
        return str(excinfo.value)

    message = asyncio.run(run())
    assert "HTTP 500" in message
    assert "audio cache miss" in message
    assert not (tmp_path / "out.wav").exists()


def test_unreadable_reference_audio_fails_before_network(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        raise AssertionError("no network request expected")

    async def run():
        backend = AcestepBackend(
            tmp_path / "out.wav",
            "http://127.0.0.1:8001",
            transport=httpx.MockTransport(handler),
            poll_interval=0,
        )

        async def progress(value, stage):
            pass

        with pytest.raises(RuntimeError, match="reference audio could not be read"):
            await backend.generate(
                MusicRequest(
                    prompt="x",
                    task="cover",
                    reference_audio_path=str(tmp_path / "missing.wav"),
                ),
                progress,
            )

    asyncio.run(run())
    assert calls == []
