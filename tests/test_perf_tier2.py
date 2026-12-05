"""Tier 2 performance tests: narration CFG gating, neutral-emotion filtering,
config clamps, slot scheduling, PCM pre-check, in-memory preprocessing,
director prefetch locking and cancellation-safe batch flushes.

The suite is hermetic except for ``test_in_memory_preprocess_resists_spike_
avoids_clipping_and_matches_opus``, which deliberately exercises the real
FFmpeg encoder and skips only when FFmpeg is unavailable.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import threading
import time
from array import array
from functools import lru_cache

import pytest

from app.config import StudioConfig, load_config
from app.pipeline.audio_post import (
    SAMPLE_RATE,
    decode_audio_to_pcm,
    measure_rms_dbfs,
    ogg_opus_duration_ms,
    pcm_duration_ms,
    postprocess_pcm_to_opus,
    preprocess_pcm_in_memory,
    resolve_ffmpeg_bin,
)
from app.pipeline.director import ChapterDirector, _is_neutral_emotion
from app.pipeline.quality_gate import evaluate_speech_speed
from app.pipeline.splitter import compute_content_digest
from app.pipeline.worker import StudioWorker, _SlotBudget, _order_pending_segments
from app.providers.base import TtsProvider
from app.providers.breeze_cpp import select_cfg_scale
from app.schemas import ManifestSegment
from app.store.cast_store import CastStore
from app.store.pack_store import PackStore

BOOK_URL = "https://example.com/books/perf-tier2"
BOOK_HASH = hashlib.md5(BOOK_URL.encode("utf-8")).hexdigest()

NEUTRAL_EMOTIONS = (
    "平静",
    "淡淡",
    "好奇追问",
    "冷静分析",
    "语调平缓克制，冷静沉稳。",
)
EXPRESSIVE_EMOTIONS = ("低沉克制", "怒吼", "颤声")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
@lru_cache(maxsize=None)
def _sine_pcm(duration_ms: float, amplitude: float = 9000.0) -> bytes:
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    samples = array("h")
    for index in range(frames):
        value = int(
            round(amplitude * math.sin(2.0 * math.pi * 220.0 * index / SAMPLE_RATE))
        )
        samples.append(max(-32768, min(32767, value)))
    return samples.tobytes()


def _pcm_samples(pcm: bytes) -> array:
    usable = len(pcm) - (len(pcm) % 2)
    samples = array("h")
    if usable:
        samples.frombytes(pcm[:usable])
    return samples


def _run(coro, timeout: float = 30.0):
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))


async def _await_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(0.005)


class _FakeProvider(TtsProvider):
    """Deterministic provider that can replay scripted PCM responses."""

    provider_name = "fake"

    def __init__(
        self,
        responses: list[bytes] | None = None,
        *,
        duration_ms: float = 3000.0,
        amplitude: float = 9000.0,
        delay: float = 0.0,
    ) -> None:
        self.responses = list(responses) if responses is not None else None
        self.duration_ms = duration_ms
        self.amplitude = amplitude
        self.delay = delay
        self.calls: list[dict] = []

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
        index = len(self.calls)
        self.calls.append(
            {
                "text": text,
                "voice_id": voice_id,
                "instruction": instruction,
                "cfg_scale": cfg_scale,
                "seed": seed,
            }
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.responses is not None:
            return self.responses[min(index, len(self.responses) - 1)]
        return _sine_pcm(self.duration_ms, self.amplitude)

    async def synthesize_design_pcm(self, *args, **kwargs) -> bytes:  # pragma: no cover
        raise NotImplementedError

    async def register_voice(self, *args, **kwargs) -> dict:  # pragma: no cover
        raise NotImplementedError


class _BlockingProvider(_FakeProvider):
    """Provider that parks one segment until the test releases it."""

    def __init__(self, block: asyncio.Event, started: asyncio.Event, marker: str):
        super().__init__(duration_ms=3000.0)
        self.block = block
        self.started = started
        self.marker = marker

    async def synthesize_pcm(self, text: str, *args, **kwargs) -> bytes:
        if self.marker in text:
            self.started.set()
            await self.block.wait()
        return await super().synthesize_pcm(text, *args, **kwargs)


def _make_worker(base_dir, provider, **overrides):
    values = {
        "data_dir": str(base_dir / "data"),
        "voices_dir": str(base_dir / "voices"),
        "seed_wavs_dir": str(base_dir / "seed_wavs"),
        "chapter_title_announce": False,
        "max_quality_retries": 0,
        "tts_parallel_slots": 1,
        "segment_flush_interval": 5,
    }
    values.update(overrides)
    config = StudioConfig(**values)
    store = PackStore(config.resolved_data_dir())
    worker = StudioWorker(
        store,
        provider,
        None,
        None,
        config,
        cast_store=CastStore(store.data_dir),
    )
    return config, store, worker


def _cost_worker() -> StudioWorker:
    """A worker with no store/IO, only enough state to price a segment."""
    return StudioWorker(
        pack_store=object(),
        provider=_FakeProvider(),
        config=StudioConfig(),
        cast_store=object(),
    )


def _slot_cost(worker: StudioWorker, tts_text: str, emotion: str) -> int:
    segment = ManifestSegment(
        segmentId="seg_000", text=tts_text, ttsText=tts_text, emotion=emotion
    )
    return worker._segment_slot_cost(segment)


def _seed_chapters(store: PackStore, chapters: list[dict]) -> list[str]:
    """Persist sources plus queue rows for a deterministic small book."""
    entries: list[dict] = []
    digests: list[str] = []
    for index, chapter in enumerate(chapters):
        title = str(chapter.get("title") or f"第{index + 1}章")
        paragraphs = [str(item) for item in chapter.get("paragraphs") or []]
        digest, includes_title = compute_content_digest(paragraphs, title)
        chapter_url = f"{BOOK_URL}/chapter/{index + 1}"
        store.save_source(
            BOOK_HASH,
            digest,
            {
                "schemaVersion": 2,
                "bookUrl": BOOK_URL,
                "bookTitle": "性能测试书",
                "bookHash": BOOK_HASH,
                "chapterUrl": chapter_url,
                "chapterIndex": index,
                "chapterTitle": title,
                "contentDigest": digest,
                "includesTitle": includes_title,
                "paragraphs": paragraphs,
                "stylePreset": "default",
                "dramaMode": "ai_director",
                "narratorVoiceId": "",
                "narratorVoiceName": "",
                "pronunciationMap": {},
                "defaultVoices": {},
                "cast": [],
            },
        )
        entries.append(
            {
                "contentDigest": digest,
                "chapterIndex": index,
                "chapterUrl": chapter_url,
                "chapterTitle": title,
            }
        )
        digests.append(digest)
    store.upsert_job_and_chapters(
        "job_perf_tier2", BOOK_HASH, BOOK_URL, entries, "性能测试书"
    )
    return digests


def _use_in_memory_audio(monkeypatch) -> None:
    """Deterministic stand-ins for FFmpeg in worker-level tests."""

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

    monkeypatch.setattr("app.pipeline.worker.postprocess_pcm_to_opus", fake_postprocess)
    monkeypatch.setattr("app.pipeline.worker.decode_audio_to_pcm", fake_decode)


# ---------------------------------------------------------------------------
# 1. Narration CFG gating ignores style presets and action cues
# ---------------------------------------------------------------------------
def test_narration_cfg_gating_ignores_style_preset_and_action_cues():
    config = StudioConfig(narration_cfg_gating=True, filter_neutral_emotions=True)
    director = ChapterDirector(config)
    paragraphs = [
        "陈亿尴尬地笑道：",
        "他冷笑一声，叹了口气。",
        "[叹气]他慢慢转身离开。",
    ]

    spans, _cast = _run(
        director.direct_chapter(paragraphs=paragraphs, style_preset="xianxia")
    )
    assert len(spans) == 3
    worker = _cost_worker()

    for span in spans[:2]:
        assert span.is_dialogue is False
        assert span.emotion == ""
        assert span.vocal_tag == ""
        assert select_cfg_scale(span.emotion, None, text=span.text) == 1.0
        assert _slot_cost(worker, span.text, span.emotion) == 1

    tagged = spans[2]
    assert tagged.is_dialogue is False
    assert tagged.emotion == ""
    assert tagged.vocal_tag == "[叹气]"


# ---------------------------------------------------------------------------
# 2. Neutral dialogue emotions are dropped, expressive ones survive
# ---------------------------------------------------------------------------
def test_neutral_dialogue_emotion_filtered_without_killing_expressive():
    config = StudioConfig(
        narration_cfg_gating=True,
        filter_neutral_emotions=True,
        enable_mild_emotions=False,
    )
    director = ChapterDirector(config)
    worker = _cost_worker()

    # ---- rule layer ---------------------------------------------------
    rule_paragraphs = [
        "他平静地说道：“你是谁？”",
        "她淡淡地说道：“随你。”",
    ]
    rule_spans, _cast = _run(
        director.direct_chapter(paragraphs=rule_paragraphs, style_preset="xianxia")
    )
    rule_dialogue = [span for span in rule_spans if span.is_dialogue]
    assert len(rule_dialogue) == 2
    for span in rule_dialogue:
        assert span.emotion == ""
        assert span.vocal_tag == ""
        assert select_cfg_scale(span.emotion, None, text=span.text) == 1.0
        assert _slot_cost(worker, span.text, span.emotion) == 1

    # The rule pass strips the neutral cue instructions; every LLM-vocabulary
    # neutral phrase (including the two only the model emits) is recognised.
    assert all(
        _is_neutral_emotion(emotion, enable_mild_emotions=False)
        for emotion in NEUTRAL_EMOTIONS
    )

    # ---- _apply_llm_attributions: neutral -----------------------------
    neutral_paragraphs = ["他说：“我明白了。”"] * len(NEUTRAL_EMOTIONS)
    neutral_spans, _cast = _run(
        director.direct_chapter(paragraphs=neutral_paragraphs)
    )
    neutral_indices = [
        index for index, span in enumerate(neutral_spans) if span.is_dialogue
    ]
    assert len(neutral_indices) == len(NEUTRAL_EMOTIONS)
    director._apply_llm_attributions(
        neutral_spans,
        {
            index: {"emotion": emotion}
            for index, emotion in zip(neutral_indices, NEUTRAL_EMOTIONS)
        },
    )
    for index in neutral_indices:
        span = neutral_spans[index]
        assert span.emotion == ""
        assert span.vocal_tag == ""
        assert select_cfg_scale(span.emotion, None, text=span.text) == 1.0
        assert _slot_cost(worker, span.text, span.emotion) == 1

    # ---- _apply_llm_attributions: expressive --------------------------
    expressive_paragraphs = ["他说：“我明白了。”"] * (
        len(EXPRESSIVE_EMOTIONS) + 1
    )
    expressive_spans, _cast = _run(
        director.direct_chapter(paragraphs=expressive_paragraphs)
    )
    expressive_indices = [
        index for index, span in enumerate(expressive_spans) if span.is_dialogue
    ]
    assert len(expressive_indices) == len(EXPRESSIVE_EMOTIONS) + 1
    director._apply_llm_attributions(
        expressive_spans,
        {
            expressive_indices[0]: {"emotion": "低沉克制"},
            expressive_indices[1]: {"emotion": "怒吼"},
            expressive_indices[2]: {"emotion": "颤声"},
            expressive_indices[3]: {"vocal": "[笑]"},
        },
    )
    for index, emotion in zip(expressive_indices[:3], EXPRESSIVE_EMOTIONS):
        span = expressive_spans[index]
        assert span.emotion == emotion
        assert select_cfg_scale(span.emotion, None, text=span.text) == 2.5
        assert _slot_cost(worker, span.text, span.emotion) == 2

    laugh = expressive_spans[expressive_indices[3]]
    assert laugh.vocal_tag == "[笑]"
    laugh_tts = f"[笑]{laugh.text}"
    assert select_cfg_scale(laugh.emotion, None, text=laugh_tts) == 2.5
    assert _slot_cost(worker, laugh_tts, laugh.emotion) == 2

    # A non-neutral narration instruction from the LLM is preserved.
    narration_spans, _cast = _run(
        director.direct_chapter(paragraphs=["夜色沉沉，风声穿过长廊。"])
    )
    assert len(narration_spans) == 1
    assert narration_spans[0].is_dialogue is False
    director._apply_llm_attributions(
        narration_spans, {0: {"emotion": "低沉克制"}}
    )
    assert narration_spans[0].emotion == "低沉克制"


# ---------------------------------------------------------------------------
# 3. Tier 2 config coercion and clamping
# ---------------------------------------------------------------------------
_CONFIG_ENV_NAMES = (
    "BREEZE_NARRATION_CFG_GATING",
    "BREEZE_FILTER_NEUTRAL_EMOTIONS",
    "BREEZE_OPUS_COMPRESSION_LEVEL",
    "BREEZE_DIRECTOR_PREFETCH_CHAPTERS",
    "BREEZE_SEGMENT_FLUSH_INTERVAL",
    "BREEZE_ASR_CHECK_ENABLED",
    "BREEZE_ASR_CHECK_DEVICE",
)


def test_config_tier2_coercion_and_clamping(monkeypatch, tmp_path):
    for name in _CONFIG_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

    base = tmp_path / "tier2.yaml"
    base.write_text(
        "narration_cfg_gating: true\n"
        "filter_neutral_emotions: true\n"
        "opus_compression_level: -2\n"
        "director_prefetch_chapters: -1\n"
        "segment_flush_interval: 0\n"
        "asr_check:\n"
        "  enabled: true\n"
        "  device: cpu\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("BREEZE_NARRATION_CFG_GATING", "false")
    monkeypatch.setenv("BREEZE_FILTER_NEUTRAL_EMOTIONS", "0")
    config = load_config(base)
    assert config.narration_cfg_gating is False
    assert config.filter_neutral_emotions is False
    assert config.opus_compression_level == 0
    assert config.director_prefetch_chapters == 0
    assert config.segment_flush_interval == 1
    assert config.asr_check_enabled is True
    assert config.asr_check_device == "cpu"

    monkeypatch.setenv("BREEZE_OPUS_COMPRESSION_LEVEL", "99")
    monkeypatch.setenv("BREEZE_DIRECTOR_PREFETCH_CHAPTERS", "9")
    upper = load_config(base)
    assert upper.opus_compression_level == 10
    assert upper.director_prefetch_chapters == 3
    assert upper.segment_flush_interval == 1

    cuda = tmp_path / "asr_cuda.yaml"
    cuda.write_text(
        "asr_check:\n  enabled: true\n  device: cuda\n", encoding="utf-8"
    )
    monkeypatch.delenv("BREEZE_ASR_CHECK_DEVICE", raising=False)
    cuda_config = load_config(cuda)
    assert cuda_config.asr_check_enabled is True
    assert cuda_config.asr_check_device == "cuda"

    monkeypatch.setenv("BREEZE_ASR_CHECK_DEVICE", "cpu")
    assert load_config(cuda).asr_check_device == "cpu"


# ---------------------------------------------------------------------------
# 4. Slot budget avoids head-of-line blocking; LPT rounds stay interleaved
# ---------------------------------------------------------------------------
def test_slot_budget_no_hol_blocking_and_interleaved_lpt_order():
    async def scenario():
        budget = _SlotBudget(4, max_bypass=3)
        events: list[str] = []

        holders = []
        for _ in range(3):
            context = budget.acquire(1)
            await context.__aenter__()
            holders.append(context)

        async def heavy():
            async with budget.acquire(2):
                events.append("heavy")

        async def light(index: int):
            async with budget.acquire(1):
                await asyncio.sleep(0.01)
                events.append(f"light{index}")

        heavy_task = asyncio.create_task(heavy())
        await asyncio.sleep(0)
        light_tasks = [
            asyncio.create_task(light(index)) for index in range(5)
        ]
        # Wait until every bypassed light task has actually completed; the
        # heavy request is still parked behind max_bypass == 3.
        await _await_until(lambda: len(events) >= 3)

        # Exactly max_bypass light tasks slipped past the waiting heavy one.
        assert events == ["light0", "light1", "light2"]
        assert heavy_task.done() is False

        # Freeing one held slot must admit the heavy request first; the
        # remaining light tasks are past the bypass allowance.
        await holders[0].__aexit__(None, None, None)
        await asyncio.wait_for(heavy_task, timeout=5.0)
        assert events[:4] == ["light0", "light1", "light2", "heavy"]

        for context in holders[1:]:
            await context.__aexit__(None, None, None)
        await asyncio.wait_for(asyncio.gather(*light_tasks), timeout=5.0)
        assert len(events) == 6
        assert events.index("heavy") == 3
        assert events.index("heavy") < events.index("light3")
        assert events.index("heavy") < events.index("light4")
        assert set(events[4:]) == {"light3", "light4"}

    _run(scenario())

    # ---- LPT bucket ordering -----------------------------------------
    def segment(index: int, length: int, heavy: bool) -> ManifestSegment:
        text = chr(ord("a") + index) * length
        return ManifestSegment(
            segmentId=f"seg_{index:03d}",
            text=text,
            ttsText=text,
            emotion="怒吼" if heavy else "",
        )

    segments = [
        segment(0, 20, True),
        segment(1, 40, True),
        segment(2, 10, False),
        segment(3, 30, False),
        segment(4, 50, True),
        segment(5, 5, False),
        segment(6, 25, True),
    ]
    cost_fn = lambda item: 2 if item.emotion else 1  # noqa: E731
    ordered = _order_pending_segments(segments, cost_fn, capacity=5)

    assert [item.segmentId for item in ordered] == [
        "seg_004",
        "seg_001",
        "seg_003",
        "seg_006",
        "seg_000",
        "seg_002",
        "seg_005",
    ]
    buckets = [ordered[:3], ordered[3:6], ordered[6:]]
    assert [[cost_fn(item) for item in bucket] for bucket in buckets] == [
        [2, 2, 1],
        [2, 2, 1],
        [1],
    ]
    for bucket in buckets[:2]:
        assert len(bucket[0].ttsText) >= len(bucket[1].ttsText)
        assert len(bucket[1].ttsText) > len(bucket[2].ttsText)
    light_lengths = [len(buckets[0][2].ttsText), len(buckets[1][2].ttsText)]
    light_lengths.append(len(buckets[2][0].ttsText))
    assert light_lengths == [30, 10, 5]


# ---------------------------------------------------------------------------
# 5. PCM pre-check skips redundant Opus encodes and keeps the best fallback
# ---------------------------------------------------------------------------
def test_pcm_precheck_skips_opus_encode_and_keeps_best_fallback(
    tmp_path, monkeypatch
):
    encoded: list[bytes] = []

    def fake_postprocess(
        pcm,
        sample_rate=SAMPLE_RATE,
        bitrate="40k",
        ffmpeg_bin="",
        compression_level=5,
        **_kwargs,
    ):
        encoded.append(bytes(pcm))
        return b"OggS" + pcm

    monkeypatch.setattr(
        "app.pipeline.worker.postprocess_pcm_to_opus", fake_postprocess
    )
    monkeypatch.setattr(
        "app.pipeline.worker.decode_audio_to_pcm",
        lambda data, sample_rate=SAMPLE_RATE, ffmpeg_bin="": data[4:],
    )

    text = "测" * 16
    segment = ManifestSegment(
        segmentId="seg_000",
        text=text,
        ttsText=text,
        voiceId="voice_test",
        emotion="",
    )
    assert evaluate_speech_speed(text, 50)[0] == "warn_speed"
    assert evaluate_speech_speed(text, 3000) == ("ok", "")

    # Scenario A: a fast first take is skipped, only the second is encoded.
    fast_pcm = _sine_pcm(50.0)
    good_pcm = _sine_pcm(3000.0)
    provider = _FakeProvider(responses=[fast_pcm, good_pcm])
    _config, _store, worker = _make_worker(
        tmp_path / "scenario_a", provider, max_quality_retries=2
    )
    stats: dict[str, int] = {}
    result = _run(worker._synthesize_segment(segment, stats=stats))
    assert len(encoded) == 1
    assert encoded[0] == good_pcm
    assert result["qualityFlag"] == "ok"
    assert result["durationMs"] == 3000
    assert stats.get("skipped_encodes") == 1

    # Scenario B: the fallback candidate wins and is encoded exactly once.
    encoded.clear()
    mild_pcm = _sine_pcm(1600.0)
    assert evaluate_speech_speed(text, 1600)[0] == "warn_speed"
    provider_b = _FakeProvider(responses=[mild_pcm, b""])
    _config_b, _store_b, worker_b = _make_worker(
        tmp_path / "scenario_b", provider_b, max_quality_retries=1
    )
    result_b = _run(worker_b._synthesize_segment(segment))
    assert len(encoded) == 1
    assert encoded[0] == mild_pcm
    assert result_b["qualityFlag"] == "warn_speed"
    assert result_b["durationMs"] == 1600


# ---------------------------------------------------------------------------
# 6. Spike-resistant in-memory preprocessing and real FFmpeg/Opus parity
# ---------------------------------------------------------------------------
def _spike_then_speech_pcm() -> bytes:
    silence_samples = int(SAMPLE_RATE * 0.4)
    speech_samples = int(SAMPLE_RATE * 0.6)
    total = silence_samples + speech_samples + silence_samples
    samples = array("h", [0]) * total
    samples[int(SAMPLE_RATE * 0.1)] = 30000  # one-sample spike in the lead-in
    for index in range(speech_samples):
        samples[silence_samples + index] = int(
            round(22000.0 * math.sin(2.0 * math.pi * 220.0 * index / SAMPLE_RATE))
        )
    return samples.tobytes()


def test_in_memory_preprocess_resists_spike_avoids_clipping_and_matches_opus():
    pcm = _spike_then_speech_pcm()

    trimmed = preprocess_pcm_in_memory(pcm, SAMPLE_RATE)
    trimmed_ms = pcm_duration_ms(trimmed, SAMPLE_RATE)
    # 600 ms speech + 30 ms head pad + 50 ms tail pad, spike ignored.
    assert 640 <= trimmed_ms <= 740
    assert len(trimmed) < len(pcm)
    assert 30000 not in _pcm_samples(trimmed)

    # The 8 ms fades are observable when the pads are disabled: the head and
    # tail ramps must match a smooth linear 192-sample attenuation.
    faded = preprocess_pcm_in_memory(
        pcm, SAMPLE_RATE, pad_start_ms=0, pad_end_ms=0
    )
    source = _pcm_samples(pcm)
    output = _pcm_samples(faded)
    speech_start = int(SAMPLE_RATE * 0.4)
    speech_end = speech_start + int(SAMPLE_RATE * 0.6)
    fade_samples = int(SAMPLE_RATE * 0.008)
    assert fade_samples == 192
    assert len(output) == speech_end - speech_start
    assert list(output[:fade_samples]) == [
        int(source[speech_start + index] * (index / fade_samples))
        for index in range(fade_samples)
    ]
    assert list(output[-fade_samples:]) == [
        int(
            source[speech_end - fade_samples + index]
            * ((fade_samples - 1 - index) / fade_samples)
        )
        for index in range(fade_samples)
    ]
    assert output[0] == 0
    assert output[-1] == 0

    try:
        ffmpeg_bin = resolve_ffmpeg_bin()
    except RuntimeError as exc:  # pragma: no cover - depends on host install
        pytest.skip(str(exc))

    loud_pcm = _sine_pcm(1200.0, amplitude=26000.0)
    opus = postprocess_pcm_to_opus(
        loud_pcm, SAMPLE_RATE, "40k", ffmpeg_bin, compression_level=5
    )
    assert opus.startswith(b"OggS")

    header_ms = ogg_opus_duration_ms(opus)
    assert header_ms is not None
    decoded = decode_audio_to_pcm(opus, SAMPLE_RATE, ffmpeg_bin)
    decoded_ms = pcm_duration_ms(decoded, SAMPLE_RATE)
    assert abs(header_ms - decoded_ms) <= 30

    samples = _pcm_samples(decoded)
    assert samples
    peak = max(abs(value) for value in samples)
    assert peak > 0
    assert peak < 32767
    assert sum(1 for value in samples if abs(value) >= 32000) == 0
    assert measure_rms_dbfs(decoded) > -40.0


# ---------------------------------------------------------------------------
# 7. Director prefetch: cast ordering, plan lock and invalidation
# ---------------------------------------------------------------------------
def test_director_prefetch_locking_cast_order_and_invalidation(
    tmp_path, monkeypatch
):
    _use_in_memory_audio(monkeypatch)
    prefetch_config = {
        "llm_base_url": "http://llm.local/v1",
        "director_prefetch_chapters": 1,
    }
    chapter_one = {
        "title": "第一章 重逢",
        "paragraphs": [
            "林凡说道：“你终于来了。”",
            "夜色沉沉，风声穿过长廊。",
            "苏婉说道：“我等你很久了。”",
        ],
    }
    chapter_two = {
        "title": "第二章 夜探",
        "paragraphs": [
            "林凡说道：“外面有人。”",
            "苏婉说道：“是谁？”",
        ],
    }

    # ---- (a) prefetch sees ch0's cast and process_chapter prefetch-hits --
    config_a, store_a, worker_a = _make_worker(
        tmp_path / "a",
        _FakeProvider(delay=0.05),
        tts_parallel_slots=1,
        **prefetch_config,
    )
    digest_a0, digest_a1 = _seed_chapters(store_a, [chapter_one, chapter_two])

    build_calls: dict[int, list[list[str]]] = {}
    observed_status: dict[int, str] = {}
    original_build = worker_a._build_plan

    async def spy_build(source):
        index = int(source.get("chapterIndex") or 0)
        names = sorted(
            entry.name for entry in CastStore(store_a.data_dir).load_cast(BOOK_HASH)
        )
        build_calls.setdefault(index, []).append(names)
        observed_status[index] = str(
            (store_a.get_chapter_status(BOOK_HASH, digest_a0) or {}).get("status")
            or ""
        )
        return await original_build(source)

    monkeypatch.setattr(worker_a, "_build_plan", spy_build)

    async def scenario_a():
        await worker_a.process_chapter(BOOK_HASH, digest_a0)
        if worker_a._prefetch_task is not None:
            await asyncio.wait_for(worker_a._prefetch_task, timeout=15.0)
        assert store_a.load_plan(BOOK_HASH, digest_a1) is not None
        await worker_a.process_chapter(BOOK_HASH, digest_a1)
        if worker_a._prefetch_task is not None:
            await asyncio.wait_for(worker_a._prefetch_task, timeout=15.0)

    _run(scenario_a())

    assert len(build_calls.get(0, [])) == 1
    assert len(build_calls.get(1, [])) == 1
    assert observed_status[1] == "synthesizing"
    ch1_cast_seen = build_calls[1][0]
    assert "林凡" in ch1_cast_seen
    assert "苏婉" in ch1_cast_seen

    # ---- (b) _plan_lock serialises prefetch and process_chapter ---------
    config_b, store_b, worker_b = _make_worker(
        tmp_path / "b",
        _FakeProvider(),
        tts_parallel_slots=1,
        **prefetch_config,
    )
    digest_b0, digest_b1 = _seed_chapters(store_b, [chapter_one, chapter_two])
    store_b.mark_chapter_ready(BOOK_HASH, digest_b0, 1)

    build_counts = {"ch1": 0}
    original_build_b = worker_b._build_plan

    async def slow_build(source):
        if int(source.get("chapterIndex") or 0) == 1:
            build_counts["ch1"] += 1
            await asyncio.sleep(0.1)
        return await original_build_b(source)

    monkeypatch.setattr(worker_b, "_build_plan", slow_build)

    async def scenario_b():
        # Hold the plan lock so both racers queue on it deterministically.
        await worker_b._plan_lock.acquire()
        prefetch_task = asyncio.create_task(
            worker_b._prefetch_loop(BOOK_HASH, digest_b0)
        )
        await asyncio.sleep(0.02)
        process_task = asyncio.create_task(
            worker_b.process_chapter(BOOK_HASH, digest_b1)
        )
        await asyncio.sleep(0.02)
        worker_b._plan_lock.release()
        await asyncio.wait_for(prefetch_task, timeout=15.0)
        await asyncio.wait_for(process_task, timeout=20.0)
        if worker_b._prefetch_task is not None:
            await asyncio.wait_for(worker_b._prefetch_task, timeout=15.0)

    _run(scenario_b())

    assert build_counts["ch1"] == 1
    cast_b = CastStore(store_b.data_dir).load_cast(BOOK_HASH)
    lin_fan = next(entry for entry in cast_b if entry.name == "林凡")
    assert lin_fan.lineCount == 1  # a duplicate build would double it

    # ---- (c) invalidate_pending_plans drops the prefetched plan only ----
    config_c, store_c, worker_c = _make_worker(
        tmp_path / "c", _FakeProvider(), **prefetch_config
    )
    digest_c0, digest_c1 = _seed_chapters(store_c, [chapter_one, chapter_two])
    store_c.mark_chapter_ready(BOOK_HASH, digest_c0, 1)

    _run(worker_c._prefetch_loop(BOOK_HASH, digest_c0))
    plan_path = store_c.plan_path(BOOK_HASH, digest_c1)
    source_path = store_c.source_path(BOOK_HASH, digest_c1)
    assert plan_path.is_file()
    assert source_path.is_file()

    assert store_c.invalidate_pending_plans(BOOK_HASH) == 1
    assert not plan_path.is_file()
    assert source_path.is_file()


# ---------------------------------------------------------------------------
# 8. Batch flush offloads to threads and survives cancellation
# ---------------------------------------------------------------------------
def test_batch_flush_offloads_to_thread_and_persists_on_cancellation(
    tmp_path, monkeypatch
):
    _use_in_memory_audio(monkeypatch)
    main_thread = threading.get_ident()

    # ---- (a) twelve segments flush in batches of five, off the loop -----
    paragraphs = [
        f"这是第{index}段用于批量刷新测试的旁白内容。" for index in range(12)
    ]
    config, store, worker = _make_worker(
        tmp_path / "flush",
        _FakeProvider(duration_ms=3000.0),
        tts_parallel_slots=2,
        segment_flush_interval=5,
    )
    digest = _seed_chapters(store, [{"title": "第一章", "paragraphs": paragraphs}])[0]

    save_threads: list[int] = []
    progress_threads: list[int] = []
    original_save = store.save_segment_results
    original_progress = store.update_chapter_progress

    def save_results(*args, **kwargs):
        save_threads.append(threading.get_ident())
        return original_save(*args, **kwargs)

    def update_progress(*args, **kwargs):
        progress_threads.append(threading.get_ident())
        return original_progress(*args, **kwargs)

    monkeypatch.setattr(store, "save_segment_results", save_results)
    monkeypatch.setattr(store, "update_chapter_progress", update_progress)

    _run(worker.process_chapter(BOOK_HASH, digest))

    assert 1 <= len(save_threads) <= 4
    assert len(save_threads) < 12
    assert all(thread_id != main_thread for thread_id in save_threads)
    assert progress_threads
    manifest = store.load_manifest(BOOK_HASH, digest)
    assert manifest is not None
    assert len(manifest["segments"]) == 12

    # ---- (b) cancelling mid-flight still persists the completed ones ----
    async def scenario():
        block = asyncio.Event()
        started = asyncio.Event()
        provider = _BlockingProvider(block, started, "第3段")
        _config, cancel_store, cancel_worker = _make_worker(
            tmp_path / "cancel",
            provider,
            tts_parallel_slots=1,
            segment_flush_interval=5,
        )
        cancel_paragraphs = [
            f"第{index}段测试旁白内容。" for index in range(6)
        ]
        cancel_digest = _seed_chapters(
            cancel_store,
            [{"title": "第二章", "paragraphs": cancel_paragraphs}],
        )[0]

        task = asyncio.create_task(
            cancel_worker.process_chapter(BOOK_HASH, cancel_digest)
        )
        await asyncio.wait_for(started.wait(), timeout=15.0)
        await _await_until(
            lambda: all(
                cancel_store.segment_path(
                    BOOK_HASH, cancel_digest, f"seg_{index:03d}"
                ).is_file()
                for index in range(3)
            )
        )
        # Let the third result also enter the dirty batch before cancelling.
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        results = cancel_store.load_segment_results(BOOK_HASH, cancel_digest)
        assert len(results) >= 3
        assert all(f"seg_{index:03d}" in results for index in range(3))

    _run(scenario())
