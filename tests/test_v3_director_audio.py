"""V3 director/audio contract tests (T1-T4).

The suite uses Mock Providers plus the real FFmpeg binary: no GPU, no network
and no running ``breeze-server`` process is required.
"""

from __future__ import annotations

import asyncio
import math
import struct
from array import array

import pytest

from app.config import StudioConfig
from app.pipeline.audio_post import (
    OPUS_SAMPLE_RATE,
    SAMPLE_RATE,
    decode_audio_to_pcm,
    encode_pcm_to_format,
    ogg_opus_duration_ms,
    pcm_duration_ms,
    postprocess_pcm_to_opus,
    resolve_ffmpeg_bin,
)
from app.pipeline.director import ChapterDirector, _is_neutral_emotion
from app.pipeline.quality_gate import evaluate_speech_speed
from app.pipeline.splitter import DirectedSpan, split_directed_spans
from app.pipeline.worker import StudioWorker, planned_segment_to_dict
from app.providers.base import TtsProvider
from app.providers.breeze_cpp import select_cfg_scale
from app.schemas import ManifestSegment


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _sine_pcm(duration_ms: float, frequency: float = 220.0, amplitude: float = 9000.0) -> bytes:
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    samples = array("h")
    for index in range(frames):
        value = int(round(amplitude * math.sin(2.0 * math.pi * frequency * index / SAMPLE_RATE)))
        samples.append(max(-32768, min(32767, value)))
    return samples.tobytes()


def _opus_head_input_rate(audio: bytes) -> int:
    assert audio[:4] == b"OggS"
    table_start = 27
    table_end = table_start + audio[26]
    packet = audio[table_end:]
    assert packet[:8] == b"OpusHead"
    return struct.unpack_from("<I", packet, 12)[0]


def _decoded_ms(audio: bytes, ffmpeg_bin: str) -> int:
    decoded = decode_audio_to_pcm(audio, OPUS_SAMPLE_RATE, ffmpeg_bin)
    return int(len(decoded) // 2 * 1000 / OPUS_SAMPLE_RATE)


def _span(
    text: str,
    *,
    paragraph_index: int = 0,
    speaker: str = "旁白",
    is_dialogue: bool = False,
    pause_after_ms: int | None = None,
) -> DirectedSpan:
    length = len(text.encode("utf-16-le")) // 2
    return DirectedSpan(
        paragraph_index=paragraph_index,
        text=text,
        is_dialogue=is_dialogue,
        open_offset_utf16=0,
        inner_start_utf16=0,
        inner_end_utf16=length,
        close_end_utf16=length,
        speaker=speaker,
        pause_after_ms=pause_after_ms,
    )


class _MockProvider(TtsProvider):
    """Deterministic provider that returns one fixed PCM buffer."""

    provider_name = "fake"

    def __init__(self, pcm: bytes) -> None:
        self.pcm = pcm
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
        self.calls.append(
            {
                "text": text,
                "voice_id": voice_id,
                "instruction": instruction,
                "cfg_scale": cfg_scale,
                "seed": seed,
            }
        )
        return self.pcm

    async def synthesize_design_pcm(self, *args, **kwargs) -> bytes:  # pragma: no cover
        raise NotImplementedError

    async def register_voice(self, *args, **kwargs) -> dict:  # pragma: no cover
        raise NotImplementedError


def _worker(provider: _MockProvider, **overrides) -> StudioWorker:
    values = {
        "max_quality_retries": 0,
        "asr_check_mode": "off",
        "tts_parallel_slots": 1,
    }
    values.update(overrides)
    return StudioWorker(
        pack_store=object(),
        provider=provider,
        config=StudioConfig(**values),
        cast_store=object(),
    )


def _run(coro, timeout: float = 60.0):
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))


@pytest.fixture(scope="module")
def ffmpeg_bin() -> str:
    try:
        return resolve_ffmpeg_bin()
    except RuntimeError:  # pragma: no cover - environment without FFmpeg
        pytest.skip("FFmpeg is not available")


# ---------------------------------------------------------------------------
# T1: no pitch shift plus quality-gate duration isolation
# ---------------------------------------------------------------------------
def test_t1_postprocess_opus_tempo_shortens_without_pitch_shift(ffmpeg_bin):
    pcm = _sine_pcm(2000.0)

    normal = postprocess_pcm_to_opus(pcm, SAMPLE_RATE, ffmpeg_bin=ffmpeg_bin, tempo=1.0)
    faster = postprocess_pcm_to_opus(pcm, SAMPLE_RATE, ffmpeg_bin=ffmpeg_bin, tempo=1.10)

    for audio in (normal, faster):
        assert audio[:4] == b"OggS"
        assert _opus_head_input_rate(audio) == OPUS_SAMPLE_RATE

    normal_ms = ogg_opus_duration_ms(normal)
    faster_ms = ogg_opus_duration_ms(faster)
    assert normal_ms is not None and faster_ms is not None
    assert abs(_decoded_ms(faster, ffmpeg_bin) - faster_ms) <= 30
    assert faster_ms / normal_ms == pytest.approx(1 / 1.10, rel=0.08)
    assert normal_ms - faster_ms > 120


def test_t1_encode_pcm_to_format_opus_tempo(ffmpeg_bin):
    pcm = _sine_pcm(1600.0)
    baseline, mime = encode_pcm_to_format(
        pcm, fmt="opus", sample_rate=SAMPLE_RATE, ffmpeg_bin=ffmpeg_bin, tempo=1.0
    )
    faster, faster_mime = encode_pcm_to_format(
        pcm, fmt="opus", sample_rate=SAMPLE_RATE, ffmpeg_bin=ffmpeg_bin, tempo=1.10
    )

    assert mime == faster_mime == "audio/ogg"
    baseline_ms = ogg_opus_duration_ms(baseline)
    faster_ms = ogg_opus_duration_ms(faster)
    assert baseline_ms is not None and faster_ms is not None
    assert faster_ms / baseline_ms == pytest.approx(1 / 1.10, rel=0.08)


def test_t1_quality_flag_uses_pre_tempo_pcm_duration(ffmpeg_bin):
    text = "这是一段用来验证无变调加速与质检时长隔离的测试旁白"
    pcm = _sine_pcm(3600.0)
    raw_ms = pcm_duration_ms(pcm, SAMPLE_RATE)
    assert evaluate_speech_speed(text, raw_ms)[0] == "ok"
    assert evaluate_speech_speed(text, int(raw_ms / 1.15))[0] == "warn_speed"

    provider = _MockProvider(pcm)
    worker = _worker(provider, output_tempo=1.15)
    segment = ManifestSegment(
        segmentId="seg_v3_t1",
        text=text,
        ttsText=text,
        emotion="",
        speaker="旁白",
    )

    result = _run(worker._synthesize_segment(segment))

    assert result["qualityFlag"] == "ok"
    assert result["opus"][:4] == b"OggS"
    encoded_ms = ogg_opus_duration_ms(result["opus"])
    assert encoded_ms is not None
    assert result["durationMs"] == encoded_ms
    assert result["durationMs"] == pytest.approx(raw_ms / 1.15, rel=0.08)
    assert result["durationMs"] < raw_ms


# ---------------------------------------------------------------------------
# T2: pause scaling and 20 ms quantisation
# ---------------------------------------------------------------------------
def test_t2_pause_scaling_quantises_to_20ms_and_keeps_title_pause():
    paragraphs = [
        _span("第一句。", paragraph_index=0),
        _span("第二句。", paragraph_index=1),
        _span("第三句。", paragraph_index=2),
    ]
    planned = split_directed_spans(
        paragraphs,
        chapter_title="第一章",
        announce_title=True,
        pause_scale=0.85,
        max_chars=150,
    )

    assert planned[0].text == "第一章"
    assert planned[0].paragraph_index == -1
    assert planned[0].pause_after_ms == 800
    # Ordinary paragraph end: 320 -> round(320 * 0.85 / 20) * 20 == 280.
    assert [item.pause_after_ms for item in planned[1:]] == [280, 280, 280]

    speaker_switch = split_directed_spans(
        [
            _span("甲说。", paragraph_index=0, speaker="甲"),
            _span("乙说。", paragraph_index=0, speaker="乙"),
        ],
        pause_scale=0.85,
    )
    assert speaker_switch[0].pause_after_ms == 160  # 180 -> 160

    same_speaker = split_directed_spans(
        [
            _span("甲说。", paragraph_index=0, speaker="甲"),
            _span("甲又说。", paragraph_index=0, speaker="甲"),
        ],
        pause_scale=0.85,
    )
    assert same_speaker[0].pause_after_ms == 100  # 120 -> 100


def test_t2_pause_floor_clamps_tiny_values():
    explicit = split_directed_spans(
        [_span("一句。", pause_after_ms=60)],
        pause_scale=0.85,
    )
    assert explicit[0].pause_after_ms == 80

    scaled = split_directed_spans(
        [
            _span("甲说。", paragraph_index=0, speaker="甲"),
            _span("甲又说。", paragraph_index=0, speaker="甲"),
        ],
        pause_scale=0.5,
    )
    assert scaled[0].pause_after_ms == 80  # 120 * 0.5 == 60 -> clamped to 80


# ---------------------------------------------------------------------------
# T3: three-tier CFG routing and emotionLevel propagation
# ---------------------------------------------------------------------------
def test_t3_select_cfg_scale_three_tier_routing():
    assert select_cfg_scale("", None, text="清晨，山间的雾慢慢散开。") == 1.0
    assert (
        select_cfg_scale("带点调侃的轻快语气", None, text="你好", emotion_level="mild")
        == 1.7
    )
    assert (
        select_cfg_scale(
            "带点调侃的轻快语气",
            None,
            text="你好",
            emotion_level="mild",
            mild_dialogue_cfg=1.6,
        )
        == 1.6
    )
    assert (
        select_cfg_scale("压低嗓音，语调微冷", None, text="走开", emotion_level="strong")
        == 2.5
    )
    assert (
        select_cfg_scale("轻笑", None, text="[笑]你好呀", emotion_level="mild") == 2.5
    )
    assert (
        select_cfg_scale("低语", 1.9, text="嘘", emotion_level="mild") == 1.9
    )


def test_t3_emotion_level_survives_until_cfg_request():
    config = StudioConfig(
        narration_cfg_gating=True,
        filter_neutral_emotions=True,
        enable_mild_emotions=True,
        output_tempo=1.0,
        max_quality_retries=0,
        asr_check_mode="off",
    )
    director = ChapterDirector(config)
    spans = [
        _span("夜色沉沉，风声穿过长廊。", paragraph_index=0, is_dialogue=False),
        _span("“今天的风真舒服。”", paragraph_index=1, speaker="林晚", is_dialogue=True),
        _span("“闭嘴！”", paragraph_index=2, speaker="陈亿", is_dialogue=True),
    ]
    director._apply_llm_attributions(
        spans,
        {
            0: {"emotion": "", "emotion_level": "none"},
            1: {"emotion": "语气轻快上扬，略带调侃", "emotion_level": "mild"},
            2: {"emotion": "压低嗓音，语调微冷带轻嗤", "emotion_level": "strong"},
        },
    )

    expected_levels = ["none", "mild", "strong"]
    expected_cfg = [1.0, 1.7, 2.5]
    assert [span.emotion_level for span in spans] == expected_levels

    provider = _MockProvider(_sine_pcm(1800.0))
    worker = _worker(provider, output_tempo=1.0)
    for span, level, cfg in zip(spans, expected_levels, expected_cfg):
        planned = split_directed_spans([span], pause_scale=0.85)[0]
        payload = planned_segment_to_dict(planned)
        assert payload["emotionLevel"] == level

        manifest = ManifestSegment(**payload)
        assert manifest.emotionLevel == level

        result = _run(worker._synthesize_segment(manifest))
        assert result["qualityFlag"] == "ok"
        assert provider.calls[-1]["cfg_scale"] == cfg


# ---------------------------------------------------------------------------
# T4: graded neutral-word filtering
# ---------------------------------------------------------------------------
def test_t4_mild_emotions_kept_but_neutral_words_cleared():
    config = StudioConfig(
        narration_cfg_gating=True,
        filter_neutral_emotions=True,
        enable_mild_emotions=True,
    )
    director = ChapterDirector(config)
    mild_words = ["调侃", "反问", "好奇追问", "急切"]
    neutral_words = ["普通陈述", "平静"]
    words = mild_words + neutral_words
    spans = [
        _span(f"“第{index}句。”", paragraph_index=index, speaker="他", is_dialogue=True)
        for index in range(len(words))
    ]

    director._apply_llm_attributions(
        spans,
        {
            index: {"emotion": word, "emotion_level": "mild"}
            for index, word in enumerate(words)
        },
    )

    for span, word in zip(spans, words):
        retained = word in mild_words
        assert _is_neutral_emotion(word, enable_mild_emotions=True) is not retained
        if retained:
            assert span.emotion == word
            assert span.emotion_level == "mild"
            assert (
                select_cfg_scale(
                    span.emotion, None, text=span.text, emotion_level=span.emotion_level
                )
                == 1.7
            )
        else:
            assert span.emotion == ""
            assert span.emotion_level == "none"
            assert select_cfg_scale(span.emotion, None, text=span.text) == 1.0


def test_t4_strict_mode_falls_back_to_v2_filtering():
    assert _is_neutral_emotion("好奇追问", enable_mild_emotions=False) is True
    assert _is_neutral_emotion("好奇追问", enable_mild_emotions=True) is False

    config = StudioConfig(
        narration_cfg_gating=True,
        filter_neutral_emotions=True,
        enable_mild_emotions=False,
    )
    director = ChapterDirector(config)
    spans = [_span("“你在想什么？”", paragraph_index=0, speaker="她", is_dialogue=True)]
    director._apply_llm_attributions(
        spans, {0: {"emotion": "好奇追问", "emotion_level": "mild"}}
    )

    assert spans[0].emotion == ""
    assert spans[0].emotion_level == "none"
    assert select_cfg_scale(spans[0].emotion, None, text=spans[0].text) == 1.0
