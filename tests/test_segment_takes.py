"""Tests for per-segment take history, timing edits and cfg/pause passthrough."""

from __future__ import annotations

import asyncio
import hashlib
import io
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.config import StudioConfig
from app.main import create_app
from app.pipeline import worker as worker_module
from app.pipeline.audio_post import SAMPLE_RATE
from app.pipeline.splitter import compute_content_digest

DESKTOP_SECRET = "desk-secret"
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _fake_pcm(duration_ms: float, seed: int = 0) -> bytes:
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    value = 1600 + (int(seed) % 13) * 101
    return value.to_bytes(2, "little", signed=True) * frames


class FakeTtsProvider:
    provider_name = "fake"

    def __init__(self) -> None:
        self.synth_calls: list[dict] = []

    async def health(self) -> dict:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict]:
        return []

    async def synthesize_pcm(
        self,
        text: str,
        voice_id: str,
        instruction: str = "",
        cfg_scale: float | None = None,
        seed: int | None = None,
        split_chars: int = 150,
    ) -> bytes:
        self.synth_calls.append(
            {
                "text": text,
                "voice_id": voice_id,
                "cfg_scale": cfg_scale,
                "seed": seed,
            }
        )
        return _fake_pcm(2000.0, int(seed or 42))


@pytest.fixture()
def env(tmp_path: Path) -> SimpleNamespace:
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        studio_token="lan-token",
        max_segment_chars=150,
        tts_parallel_slots=1,
        chapter_title_announce=False,
        max_quality_retries=0,
    )
    provider = FakeTtsProvider()
    app = create_app(
        config=config,
        provider=provider,
        start_worker=False,
        desktop_secret=DESKTOP_SECRET,
    )
    return SimpleNamespace(
        tmp_path=tmp_path,
        config=config,
        provider=provider,
        app=app,
        headers={"X-Desktop-Secret": DESKTOP_SECRET},
        pack_store=app.state.pack_store,
        worker=app.state.worker,
        manager=app.state.task_manager,
    )


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://studio.test",
    )


def _stub_worker_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_postprocess(
        pcm,
        sample_rate=SAMPLE_RATE,
        bitrate="40k",
        ffmpeg_bin="",
        compression_level=5,
        **_kwargs,
    ):
        return b"OggS" + pcm

    def fake_decode(data, sample_rate=SAMPLE_RATE, ffmpeg_bin=""):
        return data[4:]

    monkeypatch.setattr(worker_module, "postprocess_pcm_to_opus", fake_postprocess)
    monkeypatch.setattr(worker_module, "decode_audio_to_pcm", fake_decode)


def _segment(segment_id: str, **overrides) -> dict:
    segment = {
        "segmentId": segment_id,
        "paragraphIndex": 0,
        "segmentIndex": int(segment_id.rsplit("_", 1)[-1]),
        "isLastInParagraph": True,
        "charOffsetInParagraph": 0,
        "charLength": 5,
        "text": "测试内容。",
        "ttsText": "测试内容。",
        "isDialogue": False,
        "speaker": "旁白",
        "voiceId": "voice_narrator",
        "voiceName": "voice_narrator",
        "emotion": "",
        "vocalTag": "",
        "seed": 42,
        "audioFile": f"{segment_id}.opus",
        "durationMs": 400,
        "pauseAfterMs": 0,
        "qualityFlag": "ok",
        "qualityNote": "",
        "cfgScale": None,
    }
    segment.update(overrides)
    return segment


def _seed_pack(
    env: SimpleNamespace,
    book_hash: str,
    content_digest: str,
    payload: bytes,
    segments: list[dict] | None = None,
) -> None:
    store = env.pack_store
    segments = segments or [_segment("seg_000")]
    book_url = f"local://{book_hash}"
    store.save_source(
        book_hash,
        content_digest,
        {
            "schemaVersion": 2,
            "bookUrl": book_url,
            "bookTitle": "测试书",
            "bookHash": book_hash,
            "chapterUrl": f"{book_url}#ch-0",
            "chapterIndex": 0,
            "chapterTitle": "第一章",
            "paragraphs": [item["text"] for item in segments],
            "contentDigest": content_digest,
            "includesTitle": False,
        },
    )
    for item in segments:
        store.write_segment(book_hash, content_digest, item["segmentId"], payload)
    manifest = {
        "schemaVersion": 2,
        "packVersion": 1,
        "bookUrl": book_url,
        "bookHash": book_hash,
        "chapterUrl": f"{book_url}#ch-0",
        "chapterIndex": 0,
        "chapterTitle": "第一章",
        "contentDigest": content_digest,
        "includesTitle": False,
        "audioCodec": "opus",
        "sampleRate": SAMPLE_RATE,
        "warnCount": 0,
        "segments": segments,
    }
    store.save_manifest_atomic(book_hash, content_digest, manifest)
    store.save_plan(
        book_hash,
        content_digest,
        {"schemaVersion": 2, "segments": [dict(item) for item in segments]},
    )
    store.upsert_job_and_chapters(
        f"job_{book_hash[:8]}_{content_digest[:8]}",
        book_hash,
        book_url,
        [
            {
                "contentDigest": content_digest,
                "chapterIndex": 0,
                "chapterTitle": "第一章",
            }
        ],
        "测试书",
    )
    store.mark_chapter_ready(book_hash, content_digest, 1)


def _digest(env: SimpleNamespace, label: str) -> tuple[str, str]:
    book_hash = hashlib.md5(f"local://{label}".encode()).hexdigest()
    digest = compute_content_digest(["测试内容。"], "第一章")[0]
    return book_hash, digest


async def _wait_task(env: SimpleNamespace, task_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    record = None
    while time.monotonic() < deadline:
        record = env.manager.get_task(task_id)
        if record is not None and record["status"] in TERMINAL_STATUSES:
            return record
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} did not finish: {record}")


def test_regen_archives_old_audio_and_keeps_only_five_takes(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    book_hash, digest = _digest(env, "takes-archive")
    original = b"OggS-original-audio"
    _seed_pack(env, book_hash, digest, original)

    async def scenario() -> None:
        result = await env.worker.regenerate_segment(
            book_hash, digest, "seg_000"
        )
        assert result["segment"]["segmentId"] == "seg_000"
        for _ in range(6):
            await env.worker.regenerate_segment(book_hash, digest, "seg_000")

    asyncio.run(scenario())

    takes = env.pack_store.load_takes(book_hash, digest, "seg_000")
    assert takes["activeTakeId"] == "take_008"
    assert len(takes["takes"]) == 5
    assert [item["takeId"] for item in takes["takes"]] == [
        "take_004",
        "take_005",
        "take_006",
        "take_007",
        "take_008",
    ]
    take_dir = env.pack_store.takes_dir(book_hash, digest, "seg_000")
    assert sorted(path.name for path in take_dir.glob("*.opus")) == [
        f"take_{index:03d}.opus" for index in range(4, 9)
    ]
    assert not (take_dir / "take_001.opus").exists()
    assert takes["takes"][-1]["audioFile"] == "take_008.opus"


def test_takes_endpoints_and_activate_restore_audio(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    book_hash, digest = _digest(env, "takes-endpoints")
    original = b"OggS-original-audio"
    _seed_pack(env, book_hash, digest, original, [_segment("seg_000")])

    async def scenario() -> None:
        async with _client(env.app) as client:
            regen = await client.post(
                f"/api/studio/packs/{book_hash}/{digest}"
                "/segments/seg_000/regen",
                headers=env.headers,
                json={"seed": 7},
            )
            assert regen.status_code == 200, regen.text
            regen_version = regen.json()["packVersion"]

            listing = await client.get(
                f"/api/desktop/packs/{book_hash}/{digest}"
                "/segments/seg_000/takes",
                headers=env.headers,
            )
            assert listing.status_code == 200, listing.text
            body = listing.json()
            assert body["segmentId"] == "seg_000"
            assert body["activeTakeId"] == "take_002"
            assert [item["takeId"] for item in body["takes"]] == [
                "take_001",
                "take_002",
            ]

            old_audio = await client.get(
                f"/api/desktop/packs/{book_hash}/{digest}"
                "/segments/seg_000/takes/take_001.opus",
                headers=env.headers,
            )
            assert old_audio.status_code == 200
            assert old_audio.content == original

            illegal = await client.get(
                f"/api/desktop/packs/{book_hash}/{digest}"
                "/segments/seg_000/takes/take_abc.opus",
                headers=env.headers,
            )
            assert illegal.status_code == 400

            missing = await client.get(
                f"/api/desktop/packs/{book_hash}/{digest}"
                "/segments/seg_000/takes/take_999.opus",
                headers=env.headers,
            )
            assert missing.status_code == 404

            activated = await client.post(
                f"/api/desktop/packs/{book_hash}/{digest}"
                "/segments/seg_000/takes/take_001/activate",
                headers=env.headers,
            )
            assert activated.status_code == 200, activated.text
            result = activated.json()
            assert result["packVersion"] > regen_version
            assert result["segment"]["durationMs"] == 400

    asyncio.run(scenario())

    assert (
        env.pack_store.segment_path(book_hash, digest, "seg_000").read_bytes()
        == original
    )
    takes = env.pack_store.load_takes(book_hash, digest, "seg_000")
    assert takes["activeTakeId"] == "take_001"

    manifest = env.pack_store.load_manifest(book_hash, digest)
    segment = manifest["segments"][0]
    assert segment["durationMs"] == 400
    assert segment["audioFile"] == "seg_000.opus"
    assert segment["seed"] == 42
    assert manifest["packVersion"] > 1
    assert manifest["warnCount"] == sum(
        1 for item in manifest["segments"] if item["qualityFlag"] != "ok"
    )
    plan = env.pack_store.load_plan(book_hash, digest)
    assert plan["segments"][0]["durationMs"] == 400
    results = env.pack_store.load_segment_results(book_hash, digest)
    assert results["seg_000"]["durationMs"] == 400

    with pytest.raises(ValueError):
        env.pack_store.validate_take_id("../escape")
    with pytest.raises(ValueError):
        env.pack_store.validate_take_id("take_1")


def test_timing_patch_updates_without_inference(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    book_hash, digest = _digest(env, "timing")
    _seed_pack(env, book_hash, digest, b"OggS-audio")
    calls_before = len(env.provider.synth_calls)
    old_version = env.pack_store.load_manifest(book_hash, digest)["packVersion"]

    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.patch(
                f"/api/desktop/packs/{book_hash}/{digest}"
                "/segments/seg_000/timing",
                headers=env.headers,
                json={"pauseAfterMs": 321},
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["segment"]["pauseAfterMs"] == 321
            assert body["packVersion"] > old_version

            invalid = await client.patch(
                f"/api/desktop/packs/{book_hash}/{digest}"
                "/segments/seg_000/timing",
                headers=env.headers,
                json={"pauseAfterMs": 3001},
            )
            assert invalid.status_code == 400

    asyncio.run(scenario())

    assert len(env.provider.synth_calls) == calls_before
    manifest = env.pack_store.load_manifest(book_hash, digest)
    assert manifest["segments"][0]["pauseAfterMs"] == 321
    assert manifest["packVersion"] > old_version
    plan = env.pack_store.load_plan(book_hash, digest)
    assert plan["segments"][0]["pauseAfterMs"] == 321
    results = env.pack_store.load_segment_results(book_hash, digest)
    assert results["seg_000"]["pauseAfterMs"] == 321


def test_regen_and_batch_regen_pass_cfg_and_pause(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    book_hash, digest = _digest(env, "cfg-passthrough")
    _seed_pack(env, book_hash, digest, b"OggS-audio")

    async def scenario() -> None:
        async with _client(env.app) as client:
            regen = await client.post(
                f"/api/studio/packs/{book_hash}/{digest}"
                "/segments/seg_000/regen",
                headers=env.headers,
                json={"cfgScale": 2.0, "pauseAfterMs": 250},
            )
            assert regen.status_code == 200, regen.text
            result = regen.json()
            assert result["segment"]["cfgScale"] == 2.0
            assert result["segment"]["pauseAfterMs"] == 250
            assert env.provider.synth_calls[-1]["cfg_scale"] == 2.0

            batch = await client.post(
                f"/api/desktop/packs/{book_hash}/{digest}/batch-regen",
                headers=env.headers,
                json={
                    "segmentIds": ["seg_000"],
                    "cfgScale": 3.0,
                    "pauseAfterMs": 0,
                },
            )
            assert batch.status_code == 200, batch.text
            record = await _wait_task(env, batch.json()["task_id"])
            assert record["status"] == "completed", record
            assert env.provider.synth_calls[-1]["cfg_scale"] == 3.0

            illegal = await client.post(
                f"/api/desktop/packs/{book_hash}/{digest}/batch-regen",
                headers=env.headers,
                json={"segmentIds": ["seg_000"], "cfgScale": 4.0},
            )
            assert illegal.status_code == 400

    asyncio.run(scenario())

    manifest = env.pack_store.load_manifest(book_hash, digest)
    segment = manifest["segments"][0]
    assert segment["cfgScale"] == 3.0
    assert segment["pauseAfterMs"] == 0
    plan = env.pack_store.load_plan(book_hash, digest)
    assert plan["segments"][0]["cfgScale"] == 3.0
    assert plan["segments"][0]["pauseAfterMs"] == 0
    results = env.pack_store.load_segment_results(book_hash, digest)
    assert results["seg_000"]["cfgScale"] == 3.0
    assert results["seg_000"]["pauseAfterMs"] == 0


def test_pack_zip_excludes_take_history(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    book_hash, digest = _digest(env, "zip")
    _seed_pack(env, book_hash, digest, b"OggS-original")

    async def scenario() -> None:
        for _ in range(3):
            await env.worker.regenerate_segment(book_hash, digest, "seg_000")

    asyncio.run(scenario())

    take_dir = env.pack_store.takes_dir(book_hash, digest, "seg_000")
    assert list(take_dir.glob("*.opus"))

    zip_bytes, _version = env.pack_store.build_pack_zip(book_hash, digest)
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        names = archive.namelist()
    assert names == ["manifest.json", "seg_000.opus"]
    assert not any(".takes" in name for name in names)
