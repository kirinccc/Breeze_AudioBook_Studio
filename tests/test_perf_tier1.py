"""Tier 1 performance tests: slot-aware worker pipeline and Ogg/Opus duration.

The suite is hermetic except for the two tests that deliberately exercise the
real FFmpeg encoder: they validate that the header parser agrees with a decode
and that the worker never spawns a redundant decode for real Ogg/Opus bytes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import threading
from array import array

import pytest

from app.config import StudioConfig
from app.pipeline import audio_post
from app.pipeline import director as director_module
from app.pipeline.audio_post import (
    SAMPLE_RATE,
    decode_audio_to_pcm,
    ogg_opus_duration_ms,
    opus_duration_ms,
    postprocess_pcm_to_opus,
    resolve_ffmpeg_bin,
)
from app.pipeline.director import ChapterDirector
from app.pipeline.quality_gate import evaluate_speech_speed
from app.pipeline.splitter import compute_content_digest
from app.pipeline.worker import StudioWorker
from app.providers.base import TtsProvider
from app.providers.breeze_cpp import RealtimePriorityGate
from app.schemas import ManifestSegment
from app.store.cast_store import CastStore
from app.store.pack_store import PackStore

BOOK_URL = "https://example.com/books/perf-tier1"
BOOK_HASH = hashlib.md5(BOOK_URL.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _sine_pcm(duration_ms: float, amplitude: float = 9000.0) -> bytes:
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    samples = array("h")
    for index in range(frames):
        value = int(
            round(amplitude * math.sin(2.0 * math.pi * 220.0 * index / SAMPLE_RATE))
        )
        samples.append(max(-32768, min(32767, value)))
    return samples.tobytes()


def _run(coro, timeout: float = 30.0):
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))


class _ConcurrencyProvider(TtsProvider):
    """Fake provider that records overlapping ``synthesize_pcm`` calls."""

    provider_name = "fake"

    def __init__(self, delay: float = 0.02, duration_ms: float = 3000.0) -> None:
        self.delay = delay
        self.duration_ms = duration_ms
        self.calls: list[dict] = []
        self.active = 0
        self.peak = 0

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
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.calls.append(
            {
                "text": text,
                "voice_id": voice_id,
                "instruction": instruction,
                "seed": seed,
            }
        )
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            return _sine_pcm(self.duration_ms)
        finally:
            self.active -= 1

    async def synthesize_design_pcm(self, *args, **kwargs) -> bytes:  # pragma: no cover
        raise NotImplementedError

    async def register_voice(self, *args, **kwargs) -> dict:  # pragma: no cover
        raise NotImplementedError


@pytest.fixture()
def in_memory_audio(monkeypatch):
    """Deterministic stand-ins for the FFmpeg pipeline (no subprocesses)."""

    def fake_postprocess(
        pcm, sample_rate=SAMPLE_RATE, bitrate="40k", ffmpeg_bin="",
        compression_level=5, **_kwargs
    ):
        return b"OggS" + pcm

    def fake_decode(data, sample_rate=SAMPLE_RATE, ffmpeg_bin=""):
        return data[4:]

    monkeypatch.setattr(
        "app.pipeline.worker.postprocess_pcm_to_opus", fake_postprocess
    )
    monkeypatch.setattr("app.pipeline.worker.decode_audio_to_pcm", fake_decode)


@pytest.fixture(scope="module")
def ffmpeg_bin() -> str:
    try:
        return resolve_ffmpeg_bin()
    except RuntimeError as exc:  # pragma: no cover - depends on host install
        pytest.skip(str(exc))


def _make_worker(tmp_path, provider, *, asr_transcriber=None, **overrides):
    values = {
        "data_dir": str(tmp_path / "data"),
        "voices_dir": str(tmp_path / "voices"),
        "seed_wavs_dir": str(tmp_path / "seed_wavs"),
        "chapter_title_announce": False,
        "max_quality_retries": 0,
        "tts_parallel_slots": 1,
    }
    values.update(overrides)
    config = StudioConfig(**values)
    store = PackStore(config.resolved_data_dir())
    worker = StudioWorker(
        store,
        provider,
        None,
        RealtimePriorityGate(cooldown_sec=0.0),
        config,
        cast_store=CastStore(store.data_dir),
        asr_transcriber=asr_transcriber,
    )
    return config, store, worker


def _segment(
    index: int,
    text: str,
    *,
    emotion: str = "",
    is_dialogue: bool = False,
) -> dict:
    return {
        "segmentId": f"seg_{index:03d}",
        "paragraphIndex": index,
        "segmentIndex": index,
        "isLastInParagraph": True,
        "charOffsetInParagraph": 0,
        "charLength": len(text),
        "text": text,
        "ttsText": text,
        "isDialogue": is_dialogue,
        "speaker": "角色" if is_dialogue else "旁白",
        "voiceId": "voice_test",
        "voiceName": "测试音色",
        "emotion": emotion,
        "vocalTag": "",
        "seed": 42,
        "audioFile": f"seg_{index:03d}.opus",
        "durationMs": 0,
        "pauseAfterMs": 0,
        "qualityFlag": "ok",
        "qualityNote": "",
    }


def _seed_chapter(store: PackStore, segments: list[dict], title: str = "第一章"):
    paragraphs = [str(segment.get("text") or "") for segment in segments]
    digest, includes_title = compute_content_digest(paragraphs, title)
    store.save_source(
        BOOK_HASH,
        digest,
        {
            "schemaVersion": 2,
            "bookUrl": BOOK_URL,
            "bookHash": BOOK_HASH,
            "chapterUrl": f"{BOOK_URL}/chapter/1",
            "chapterIndex": 0,
            "chapterTitle": title,
            "contentDigest": digest,
            "includesTitle": includes_title,
            "paragraphs": paragraphs,
        },
    )
    store.upsert_job_and_chapters(
        "job_perf_tier1",
        BOOK_HASH,
        BOOK_URL,
        [
            {
                "contentDigest": digest,
                "chapterIndex": 0,
                "chapterUrl": f"{BOOK_URL}/chapter/1",
                "chapterTitle": title,
            }
        ],
    )
    store.save_plan(
        BOOK_HASH,
        digest,
        {"schemaVersion": 2, "segments": segments},
    )
    return digest


# ---------------------------------------------------------------------------
# 1. Ogg/Opus header duration vs FFmpeg decode
# ---------------------------------------------------------------------------
def test_ogg_header_duration_matches_decode_and_skips_subprocess(
    ffmpeg_bin, monkeypatch
):
    pcm = _sine_pcm(1200)
    opus = postprocess_pcm_to_opus(pcm, SAMPLE_RATE, "40k", ffmpeg_bin)
    assert opus.startswith(b"OggS")

    parsed = ogg_opus_duration_ms(opus)
    assert parsed is not None
    assert parsed > 0

    decoded = decode_audio_to_pcm(opus, SAMPLE_RATE, ffmpeg_bin)
    decoded_ms = int(len(decoded) / (SAMPLE_RATE * 2) * 1000)
    assert abs(parsed - decoded_ms) <= 2

    calls: list[tuple] = []

    def forbidden(*args, **kwargs):
        calls.append(args)
        raise AssertionError("opus_duration_ms must not decode a real Ogg/Opus")

    monkeypatch.setattr(audio_post, "decode_audio_to_pcm", forbidden)
    assert opus_duration_ms(opus, SAMPLE_RATE, ffmpeg_bin) == parsed
    assert calls == []


def test_ogg_header_duration_returns_none_for_non_ogg_bytes():
    assert ogg_opus_duration_ms(b"OggS" + _sine_pcm(80)) is None
    assert ogg_opus_duration_ms(b"not an ogg page at all") is None
    assert ogg_opus_duration_ms(b"") is None


# ---------------------------------------------------------------------------
# 2. Worker never decodes real FFmpeg-produced Ogg/Opus segments
# ---------------------------------------------------------------------------
def test_worker_skips_decode_for_real_ffmpeg_opus(tmp_path, ffmpeg_bin, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("must not decode real opus")

    monkeypatch.setattr("app.pipeline.worker.decode_audio_to_pcm", forbidden)

    provider = _ConcurrencyProvider(delay=0.0, duration_ms=600.0)
    _config, store, worker = _make_worker(tmp_path, provider, max_quality_retries=0)
    digest = _seed_chapter(store, [_segment(0, "你好。")])

    _run(worker.process_chapter(BOOK_HASH, digest))

    manifest = store.load_manifest(BOOK_HASH, digest)
    assert manifest is not None
    assert len(manifest["segments"]) == 1
    assert int(manifest["segments"][0]["durationMs"]) > 0
    assert manifest["segments"][0]["qualityFlag"] == "ok"
    assert (store.pack_dir(BOOK_HASH, digest) / "seg_000.opus").read_bytes()[:4] == b"OggS"


# ---------------------------------------------------------------------------
# 3. evaluate_speech_speed short/medium utterance tolerances
# ---------------------------------------------------------------------------
def test_evaluate_speech_speed_short_and_medium_tolerances():
    assert evaluate_speech_speed("嗯嗯", 180) == ("ok", "")
    assert evaluate_speech_speed("嗯嗯", 100)[0] == "warn_speed"
    assert evaluate_speech_speed("一二三四五六七", 820) == ("ok", "")
    assert evaluate_speech_speed("一二三四五六七八九十一二三", 1000)[0] == "warn_speed"


# ---------------------------------------------------------------------------
# 4. Weighted slot concurrency, gate and manifest ordering
# ---------------------------------------------------------------------------
def test_weighted_slots_reach_capacity_for_plain_narration(tmp_path, in_memory_audio):
    provider = _ConcurrencyProvider(delay=0.02, duration_ms=3000.0)
    _config, store, worker = _make_worker(tmp_path, provider, tts_parallel_slots=3)
    segments = [_segment(index, f"第{index}段测试旁白内容。") for index in range(6)]
    digest = _seed_chapter(store, segments)

    _run(worker.process_chapter(BOOK_HASH, digest))

    assert 1 < provider.peak <= 3
    assert provider.peak == 3
    manifest = store.load_manifest(BOOK_HASH, digest)
    assert manifest is not None
    assert [item["segmentId"] for item in manifest["segments"]] == [
        f"seg_{index:03d}" for index in range(6)
    ]


def test_dialogue_cost_two_serializes_under_three_slots(tmp_path, in_memory_audio):
    provider = _ConcurrencyProvider(delay=0.02, duration_ms=3000.0)
    _config, store, worker = _make_worker(tmp_path, provider, tts_parallel_slots=3)
    segments = [
        _segment(index, f"这是第{index}句愤怒对白内容。", emotion="愤怒", is_dialogue=True)
        for index in range(4)
    ]
    digest = _seed_chapter(store, segments)

    _run(worker.process_chapter(BOOK_HASH, digest))

    assert provider.peak == 1
    manifest = store.load_manifest(BOOK_HASH, digest)
    assert manifest is not None
    assert [item["segmentId"] for item in manifest["segments"]] == [
        "seg_000",
        "seg_001",
        "seg_002",
        "seg_003",
    ]


def test_single_slot_clamps_dialogue_cost_without_deadlock(tmp_path, in_memory_audio):
    provider = _ConcurrencyProvider(delay=0.0, duration_ms=3000.0)
    _config, store, worker = _make_worker(tmp_path, provider, tts_parallel_slots=1)
    segments = [
        _segment(index, f"这是第{index}句愤怒对白内容。", emotion="愤怒", is_dialogue=True)
        for index in range(3)
    ]
    digest = _seed_chapter(store, segments)

    _run(worker.process_chapter(BOOK_HASH, digest), timeout=20.0)

    manifest = store.load_manifest(BOOK_HASH, digest)
    assert manifest is not None
    assert len(manifest["segments"]) == 3
    assert provider.peak == 1


def test_background_worker_pauses_while_realtime_gate_is_held(
    tmp_path, in_memory_audio
):
    provider = _ConcurrencyProvider(delay=0.0, duration_ms=3000.0)
    _config, store, worker = _make_worker(tmp_path, provider, tts_parallel_slots=2)
    segments = [_segment(index, f"第{index}段旁白内容。") for index in range(2)]
    digest = _seed_chapter(store, segments)
    gate = worker.priority_gate

    async def scenario():
        async with gate.hold():
            task = asyncio.create_task(worker.process_chapter(BOOK_HASH, digest))
            await asyncio.sleep(0.15)
            assert provider.calls == []
            assert not task.done()
        await asyncio.wait_for(task, timeout=20.0)

    asyncio.run(scenario())
    assert provider.calls


def test_segment_slot_cost_and_slot_budget_clamping(tmp_path):
    _config, _store, worker = _make_worker(tmp_path, _ConcurrencyProvider())
    narration = ManifestSegment(segmentId="seg_000", text="旁白", ttsText="旁白")
    dialogue = ManifestSegment(
        segmentId="seg_001", text="对白", ttsText="对白", emotion="愤怒"
    )
    tagged = ManifestSegment(segmentId="seg_002", ttsText="[笑]对白")
    assert worker._segment_slot_cost(narration) == 1
    assert worker._segment_slot_cost(dialogue) == 2
    assert worker._segment_slot_cost(tagged) == 2

    from app.pipeline.worker import _SlotBudget

    async def scenario():
        budget = _SlotBudget(2)
        async with budget.acquire(9):
            assert budget._used == 2
        assert budget._used == 0

    asyncio.run(scenario())


def test_measure_opus_duration_falls_back_to_decode(tmp_path, monkeypatch):
    _config, _store, worker = _make_worker(tmp_path, _ConcurrencyProvider())
    pcm = _sine_pcm(500)
    monkeypatch.setattr(
        "app.pipeline.worker.ogg_opus_duration_ms", lambda opus: None
    )
    monkeypatch.setattr(
        "app.pipeline.worker.decode_audio_to_pcm",
        lambda opus, rate, bin: pcm,
    )
    assert asyncio.run(worker._measure_opus_duration_ms(b"OggS-mock")) == 500


def test_worker_offloads_io_and_asr_to_threads(tmp_path, in_memory_audio, monkeypatch):
    main_thread = threading.get_ident()
    thread_ids: dict[str, list[int]] = {
        "write": [],
        "results": [],
        "progress": [],
        "asr": [],
    }

    def transcriber(audio: bytes) -> str:
        thread_ids["asr"].append(threading.get_ident())
        return "这是用于线程卸载测试的长句子。"

    _config, store, worker = _make_worker(
        tmp_path,
        _ConcurrencyProvider(delay=0.0, duration_ms=3000.0),
        asr_transcriber=transcriber,
        asr_check_enabled=True,
        asr_check_model="tiny",
        asr_check_max_cer=0.25,
    )
    text = "这是用于线程卸载测试的长句子。"

    original_write = store.write_segment
    original_results = store.save_segment_results
    original_progress = store.update_chapter_progress

    def write_segment(*args, **kwargs):
        thread_ids["write"].append(threading.get_ident())
        return original_write(*args, **kwargs)

    def save_results(*args, **kwargs):
        thread_ids["results"].append(threading.get_ident())
        return original_results(*args, **kwargs)

    def update_progress(*args, **kwargs):
        thread_ids["progress"].append(threading.get_ident())
        return original_progress(*args, **kwargs)

    monkeypatch.setattr(store, "write_segment", write_segment)
    monkeypatch.setattr(store, "save_segment_results", save_results)
    monkeypatch.setattr(store, "update_chapter_progress", update_progress)
    digest = _seed_chapter(store, [_segment(0, text)])

    _run(worker.process_chapter(BOOK_HASH, digest))

    manifest = store.load_manifest(BOOK_HASH, digest)
    assert manifest is not None
    assert manifest["segments"][0]["qualityFlag"] == "ok"
    assert thread_ids["write"] and thread_ids["results"] and thread_ids["asr"]
    assert all(ident != main_thread for ident in thread_ids["write"])
    assert all(ident != main_thread for ident in thread_ids["results"])
    assert all(ident != main_thread for ident in thread_ids["asr"])
    assert any(ident != main_thread for ident in thread_ids["progress"])


# ---------------------------------------------------------------------------
# 5. ChapterDirector: one AsyncClient, concurrent windows, stable merge
# ---------------------------------------------------------------------------
class _StubLlmResponse:
    def __init__(self, content: str) -> None:
        self.status_code = 200
        self._content = content

    def json(self) -> dict:
        return {"choices": [{"message": {"content": self._content}}]}


_TAG_RE = re.compile(r"\[([QN])(\d+)\]")


def _attributions_for(window_text: str) -> str:
    items = []
    for kind, index in _TAG_RE.findall(window_text):
        number = int(index)
        if kind == "Q":
            items.append(
                {
                    "q": number,
                    "speaker": f"角色{number}",
                    "emotion": f"情绪{number}",
                }
            )
        else:
            items.append({"q": number, "emotion": f"叙述{number}"})
    return json.dumps(items, ensure_ascii=False)


class _AsyncClientSpy:
    instances: list["_AsyncClientSpy"] = []

    def __init__(self, *args, **kwargs) -> None:
        self.active = 0
        self.peak = 0
        self.requests: list[dict] = []
        type(self).instances.append(self)

    async def __aenter__(self) -> "_AsyncClientSpy":
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def post(self, url, json=None, headers=None):  # noqa: A002
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.requests.append(json or {})
        try:
            await asyncio.sleep(0.02)
            user_text = (json or {})["messages"][1]["content"]
            return _StubLlmResponse(_attributions_for(user_text))
        finally:
            self.active -= 1


def test_chapter_director_reuses_one_client_and_merges_concurrently(monkeypatch):
    _AsyncClientSpy.instances = []
    monkeypatch.setattr(
        director_module.httpx, "AsyncClient", _AsyncClientSpy
    )
    config = StudioConfig(
        llm_base_url="http://llm.local/v1",
        llm_api_key="test-key",
        llm_model="director-model",
    )
    chapters = ChapterDirector(config)

    paragraphs = []
    for index in range(50):
        narration = "夜色沉沉，风声穿过长廊。" * 8
        paragraphs.append(f"{narration}“第{index}句对白。”")

    spans, _cast = _run(
        chapters.direct_chapter(paragraphs=paragraphs, chapter_index=0)
    )

    assert len(_AsyncClientSpy.instances) == 1
    spy = _AsyncClientSpy.instances[0]
    assert len(spy.requests) >= 2
    assert spy.peak >= 2

    dialogues = [
        (index, span) for index, span in enumerate(spans) if span.is_dialogue
    ]
    assert len(dialogues) == 50
    for index, span in dialogues:
        assert span.speaker == f"角色{index}"
        assert span.emotion == f"情绪{index}"
    for index, span in enumerate(spans):
        if not span.is_dialogue:
            assert span.emotion == f"叙述{index}"
