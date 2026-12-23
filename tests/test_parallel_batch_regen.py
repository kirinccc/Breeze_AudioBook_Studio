"""Concurrency and resume-safety tests for batch segment regeneration.

Everything is hermetic: an in-memory TTS provider replaces the engine and the
worker's Ogg/Opus codec is stubbed, so no FFmpeg process or real
``breeze-server`` is needed.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.config import StudioConfig
from app.main import create_app
from app.pipeline import worker as worker_module
from app.pipeline.audio_post import SAMPLE_RATE
from app.pipeline.splitter import compute_content_digest
from app.task_manager import TaskCancelledError

DESKTOP_SECRET = "desk-secret"
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _fake_pcm(duration_ms: float = 800.0, seed: int = 0) -> bytes:
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    value = 1800 + (int(seed) % 11) * 97
    return value.to_bytes(2, "little", signed=True) * frames


class ConcurrencyProvider:
    """Records the peak number of concurrent (weighted) synthesis calls."""

    provider_name = "fake"

    def __init__(self, synth_ms: float = 25.0) -> None:
        self.synth_ms = synth_ms
        self.calls: list[dict] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.weighted = 0
        self.max_weighted = 0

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
        cost = 2 if (instruction or (cfg_scale is not None and cfg_scale != 1.0)) else 1
        self.calls.append(
            {
                "text": text,
                "voice_id": voice_id,
                "instruction": instruction,
                "cfg_scale": cfg_scale,
                "seed": seed,
            }
        )
        self.in_flight += 1
        self.weighted += cost
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        self.max_weighted = max(self.max_weighted, self.weighted)
        try:
            await asyncio.sleep(self.synth_ms / 1000.0)
            duration_ms = max(300.0, len(text) * 190.0)
            return _fake_pcm(duration_ms, int(seed or 42))
        finally:
            self.in_flight -= 1
            self.weighted -= cost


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


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    _stub_worker_audio(monkeypatch)
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        studio_token="",
        port=8081,
        max_segment_chars=150,
        tts_parallel_slots=4,
        segment_flush_interval=2,
        chapter_title_announce=False,
        max_quality_retries=0,
        asr_check_mode="off",
    )
    provider = ConcurrencyProvider()
    app = create_app(
        config=config,
        provider=provider,
        start_worker=False,
        desktop_secret=DESKTOP_SECRET,
        config_path=tmp_path / "config.yaml",
    )
    return SimpleNamespace(
        tmp_path=tmp_path,
        config=config,
        provider=provider,
        app=app,
        headers={"X-Desktop-Secret": DESKTOP_SECRET},
        pack_store=app.state.pack_store,
        cast_store=app.state.cast_store,
        voice_store=app.state.voice_store,
        worker=app.state.worker,
        manager=app.state.task_manager,
    )


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://studio.test"
    )


def _segment(
    segment_id: str,
    *,
    text: str,
    speaker: str = "旁白",
    voice_id: str = "voice_narrator",
    is_dialogue: bool = False,
    emotion: str = "",
) -> dict:
    return {
        "segmentId": segment_id,
        "paragraphIndex": 0,
        "segmentIndex": int(segment_id.rsplit("_", 1)[-1]),
        "isLastInParagraph": True,
        "charOffsetInParagraph": 0,
        "charLength": len(text),
        "text": text,
        "ttsText": text,
        "isDialogue": is_dialogue,
        "speaker": speaker,
        "voiceId": voice_id,
        "voiceName": voice_id,
        "emotion": emotion,
        "vocalTag": "",
        "seed": 42,
        "audioFile": f"{segment_id}.opus",
        "durationMs": 400,
        "pauseAfterMs": 0,
        "qualityFlag": "ok",
        "qualityNote": "",
    }


def _digest(texts: list[str]) -> str:
    return compute_content_digest(list(texts), "第一章")[0]


def _seed_chapter(
    env: SimpleNamespace,
    book_hash: str,
    content_digest: str,
    segments: list[dict],
) -> None:
    store = env.pack_store
    book_url = f"local://{book_hash}"
    store.save_plan(
        book_hash,
        content_digest,
        {"schemaVersion": 2, "segments": [dict(item) for item in segments]},
    )
    for segment in segments:
        store.write_segment(
            book_hash,
            content_digest,
            segment["segmentId"],
            b"OggS-old-" + segment["segmentId"].encode(),
        )
    store.save_manifest_atomic(
        book_hash,
        content_digest,
        {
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
        },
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


async def _wait_task(
    env: SimpleNamespace, task_id: str, timeout: float = 15.0
) -> dict:
    deadline = time.monotonic() + timeout
    record: dict | None = None
    while time.monotonic() < deadline:
        record = env.manager.get_task(task_id)
        if record is not None and record["status"] in TERMINAL_STATUSES:
            return record
        await asyncio.sleep(0.01)
    raise AssertionError(f"task {task_id} did not finish: {record}")


# ---------------------------------------------------------------------------
# 1. Concurrency, batch flush and take history
# ---------------------------------------------------------------------------
def test_batch_regenerates_six_narration_segments_concurrently(
    env: SimpleNamespace,
) -> None:
    book_hash = hashlib.md5(b"local://parallel-batch").hexdigest()
    texts = [
        "第一句旁白，内容稍长一些以便观察调度。",
        "第二句旁白。",
        "第三句旁白，长度适中。",
        "第四句旁白。",
        "第五句旁白，也不算太短。",
        "第六句旁白。",
    ]
    digest = _digest(texts)
    segments = [
        _segment(f"seg_{index:03d}", text=text)
        for index, text in enumerate(texts)
    ]
    _seed_chapter(env, book_hash, digest, segments)
    segment_ids = [segment["segmentId"] for segment in segments]

    async def scenario() -> dict:
        return await env.worker.regenerate_segments_batch(
            book_hash,
            digest,
            segment_ids,
            voice_id="voice_new",
            cfg_scale=1.0,
        )

    result = asyncio.run(scenario())

    assert result["regenerated"] == 6
    assert int(result["packVersion"]) > 1
    assert result["warnCount"] == 0
    assert env.provider.max_in_flight >= 3

    manifest = env.pack_store.load_manifest(book_hash, digest)
    assert int(manifest["packVersion"]) == int(result["packVersion"])
    assert all(segment["voiceId"] == "voice_new" for segment in manifest["segments"])
    assert all(
        segment["voiceName"] == "voice_new" for segment in manifest["segments"]
    )

    plan = env.pack_store.load_plan(book_hash, digest)
    assert all(segment["voiceId"] == "voice_new" for segment in plan["segments"])

    results = env.pack_store.load_segment_results(book_hash, digest)
    assert set(results) == set(segment_ids)
    for segment_id in segment_ids:
        row = results[segment_id]
        assert row["audioFile"] == f"{segment_id}.opus"
        assert int(row["durationMs"]) > 0
        assert row["cfgScale"] == 1.0
        takes = env.pack_store.load_takes(book_hash, digest, segment_id)
        take_ids = [item["takeId"] for item in takes["takes"]]
        assert "take_001" in take_ids
        assert "take_002" in take_ids
        assert takes["activeTakeId"] == "take_002"


# ---------------------------------------------------------------------------
# 2. Dialogue 2-slot budget
# ---------------------------------------------------------------------------
def test_batch_respects_two_slot_dialogue_budget(env: SimpleNamespace) -> None:
    book_hash = hashlib.md5(b"local://parallel-slots").hexdigest()
    texts = ["甲说。", "乙说。", "旁白一。", "旁白二。", "旁白三。", "旁白四。"]
    digest = _digest(texts)
    segments = [
        _segment(
            "seg_000",
            text="甲说，声音很低。",
            speaker="甲",
            voice_id="voice_old",
            is_dialogue=True,
            emotion="低沉",
        ),
        _segment(
            "seg_001",
            text="乙说，语速很快。",
            speaker="乙",
            voice_id="voice_old",
            is_dialogue=True,
            emotion="急促",
        ),
        _segment("seg_002", text="旁白一。", voice_id="voice_old"),
        _segment("seg_003", text="旁白二。", voice_id="voice_old"),
        _segment("seg_004", text="旁白三。", voice_id="voice_old"),
        _segment("seg_005", text="旁白四。", voice_id="voice_old"),
    ]
    _seed_chapter(env, book_hash, digest, segments)

    async def scenario() -> dict:
        return await env.worker.regenerate_segments_batch(
            book_hash,
            digest,
            [segment["segmentId"] for segment in segments],
            voice_id="voice_new",
        )

    result = asyncio.run(scenario())

    assert result["regenerated"] == 6
    assert env.provider.max_weighted <= 4
    assert env.provider.max_in_flight >= 2
    assert env.provider.max_weighted >= 3
    dialogue_cfgs = [
        call["cfg_scale"]
        for call in env.provider.calls
        if call["instruction"]
    ]
    assert dialogue_cfgs and all(cfg == 2.5 for cfg in dialogue_cfgs)


# ---------------------------------------------------------------------------
# 3. System hold must not deadlock the batch
# ---------------------------------------------------------------------------
def test_batch_under_system_hold_does_not_deadlock(env: SimpleNamespace) -> None:
    book_hash = hashlib.md5(b"local://parallel-hold").hexdigest()
    digest = _digest(["甲说话。", "乙说话。"])
    segments = [
        _segment("seg_000", text="甲说话。", voice_id="voice_old"),
        _segment("seg_001", text="乙说话。", voice_id="voice_old"),
    ]
    _seed_chapter(env, book_hash, digest, segments)
    worker = env.worker

    async def scenario() -> dict:
        worker.acquire_system_hold()
        try:
            return await asyncio.wait_for(
                worker.regenerate_segments_batch(
                    book_hash,
                    digest,
                    ["seg_000", "seg_001"],
                    voice_id="voice_new",
                ),
                timeout=5,
            )
        finally:
            worker.release_system_hold()

    result = asyncio.run(scenario())

    assert result["regenerated"] == 2
    assert worker.is_system_held is False
    manifest = env.pack_store.load_manifest(book_hash, digest)
    assert all(segment["voiceId"] == "voice_new" for segment in manifest["segments"])


# ---------------------------------------------------------------------------
# 4. Cancellation keeps the finished segments on disk
# ---------------------------------------------------------------------------
def test_cancel_flushes_completed_segments_without_losing_progress(
    env: SimpleNamespace,
) -> None:
    env.config.tts_parallel_slots = 2
    env.provider.synth_ms = 30.0
    book_hash = hashlib.md5(b"local://parallel-cancel").hexdigest()
    texts = [f"第{index}句旁白内容。" for index in range(8)]
    digest = _digest(texts)
    segments = [
        _segment(f"seg_{index:03d}", text=text, voice_id="voice_old")
        for index, text in enumerate(texts)
    ]
    _seed_chapter(env, book_hash, digest, segments)

    cancelled = asyncio.Event()
    completed_ids: list[str] = []

    def on_segment_done(segment_id: str, _result: dict) -> None:
        completed_ids.append(segment_id)
        cancelled.set()

    def check_cancelled() -> None:
        if cancelled.is_set():
            raise TaskCancelledError("cancelled midway")

    async def scenario() -> None:
        with pytest.raises(TaskCancelledError):
            await env.worker.regenerate_segments_batch(
                book_hash,
                digest,
                [segment["segmentId"] for segment in segments],
                voice_id="voice_new",
                check_cancelled=check_cancelled,
                on_segment_done=on_segment_done,
            )

    asyncio.run(scenario())

    assert completed_ids, "at least one segment should finish before cancelling"
    manifest = env.pack_store.load_manifest(book_hash, digest)
    by_id = {segment["segmentId"]: segment for segment in manifest["segments"]}
    refreshed = [seg_id for seg_id, seg in by_id.items() if seg["voiceId"] == "voice_new"]
    pending = [seg_id for seg_id, seg in by_id.items() if seg["voiceId"] == "voice_old"]
    assert refreshed, "finished segments must be persisted with the new voice"
    assert pending, "unfinished segments must keep the old voice"
    assert set(refreshed) >= set(completed_ids)
    # results.json was flushed for every persisted segment.
    results = env.pack_store.load_segment_results(book_hash, digest)
    assert set(refreshed) <= set(results)


# ---------------------------------------------------------------------------
# 5. cast_regen_all smart resume
# ---------------------------------------------------------------------------
def _cast_segments(
    *, target: int, old: int
) -> list[dict]:
    segments = [
        _segment(
            f"seg_{index:03d}",
            text=f"Alice line {index}.",
            speaker="Alice",
            voice_id="voice_new",
        )
        for index in range(target)
    ]
    segments += [
        _segment(
            f"seg_{index:03d}",
            text=f"Alice old line {index}.",
            speaker="Alice",
            voice_id="voice_old",
        )
        for index in range(target, target + old)
    ]
    return segments


def _run_cast_regen(
    env: SimpleNamespace,
    label: str,
    segments: list[dict],
    *,
    skip_matching_voice: bool | None = None,
) -> tuple[dict, str, str]:
    book_hash = hashlib.md5(f"local://{label}".encode()).hexdigest()
    digest = _digest([segment["ttsText"] for segment in segments])
    _seed_chapter(env, book_hash, digest, segments)
    payload: dict = {"voiceId": "voice_new"}
    if skip_matching_voice is not None:
        payload["skipMatchingVoice"] = skip_matching_voice

    async def scenario() -> dict:
        async with _client(env.app) as client:
            response = await client.post(
                f"/api/desktop/books/{book_hash}/cast/Alice/regen-all",
                headers=env.headers,
                json=payload,
            )
            assert response.status_code == 200, response.text
            return await _wait_task(env, response.json()["task_id"])

    record = asyncio.run(scenario())
    assert record["status"] == "completed", record
    return record["result"], book_hash, digest


def test_cast_regen_all_auto_resumes_mixed_voice(env: SimpleNamespace) -> None:
    segments = _cast_segments(target=2, old=2)
    result, book_hash, digest = _run_cast_regen(env, "cast-mixed", segments)

    assert result["skipped"] == 2
    assert result["regenerated"] == 2
    assert set(result["affectedSegments"]) == {"seg_002", "seg_003"}
    manifest = env.pack_store.load_manifest(book_hash, digest)
    assert all(segment["voiceId"] == "voice_new" for segment in manifest["segments"])


def test_cast_regen_all_recomputes_when_all_voices_are_old(
    env: SimpleNamespace,
) -> None:
    segments = _cast_segments(target=0, old=3)
    result, _, _ = _run_cast_regen(env, "cast-all-old", segments)

    assert result["skipped"] == 0
    assert result["regenerated"] == 3


def test_cast_regen_all_refreshes_when_all_voices_already_match(
    env: SimpleNamespace,
) -> None:
    segments = _cast_segments(target=3, old=0)
    result, _, _ = _run_cast_regen(env, "cast-all-new", segments)

    assert result["skipped"] == 0
    assert result["regenerated"] == 3


def test_cast_regen_all_skip_false_forces_full_recompute(
    env: SimpleNamespace,
) -> None:
    segments = _cast_segments(target=2, old=2)
    result, _, _ = _run_cast_regen(
        env, "cast-force", segments, skip_matching_voice=False
    )

    assert result["skipped"] == 0
    assert result["regenerated"] == 4
    assert len(result["affectedSegments"]) == 4


def test_cast_regen_all_rejects_non_boolean_skip_matching_voice(
    env: SimpleNamespace,
) -> None:
    book_hash = hashlib.md5(b"local://cast-bad-skip").hexdigest()
    digest = _digest(["Alice line."])
    _seed_chapter(
        env,
        book_hash,
        digest,
        [_segment("seg_000", text="Alice line.", speaker="Alice", voice_id="voice_old")],
    )

    async def scenario() -> int:
        async with _client(env.app) as client:
            response = await client.post(
                f"/api/desktop/books/{book_hash}/cast/Alice/regen-all",
                headers=env.headers,
                json={"voiceId": "voice_new", "skipMatchingVoice": "yes"},
            )
            return response.status_code

    assert asyncio.run(scenario()) == 400


# ---------------------------------------------------------------------------
# 6. batch_regen end to end through the desktop API
# ---------------------------------------------------------------------------
def test_batch_regen_endpoint_uses_concurrent_pipeline(
    env: SimpleNamespace,
) -> None:
    book_hash = hashlib.md5(b"local://batch-endpoint").hexdigest()
    texts = ["甲说话。", "乙说话。"]
    digest = _digest(texts)
    segments = [
        _segment("seg_000", text="甲说话。", voice_id="voice_old"),
        _segment("seg_001", text="乙说话。", voice_id="voice_old"),
    ]
    _seed_chapter(env, book_hash, digest, segments)

    async def scenario() -> dict:
        async with _client(env.app) as client:
            response = await client.post(
                f"/api/desktop/packs/{book_hash}/{digest}/batch-regen",
                headers=env.headers,
                json={
                    "segmentIds": ["seg_000", "seg_001"],
                    "voiceId": "voice_new",
                },
            )
            assert response.status_code == 200, response.text
            return await _wait_task(env, response.json()["task_id"])

    record = asyncio.run(scenario())

    assert record["status"] == "completed", record
    result = record["result"]
    assert result["regenerated"] == 2
    manifest = env.pack_store.load_manifest(book_hash, digest)
    assert all(segment["voiceId"] == "voice_new" for segment in manifest["segments"])
    assert int(manifest["packVersion"]) == int(result["packVersion"])
    for segment in segments:
        takes = env.pack_store.load_takes(
            book_hash, digest, segment["segmentId"]
        )
        assert any(item["takeId"] == "take_002" for item in takes["takes"])
