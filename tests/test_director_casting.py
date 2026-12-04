"""Phase 4A regression tests: director casting, worker cast merge and baking.

Everything here is hermetic: the LLM is replaced by small recording stubs, the
TTS provider is an in-memory fake and FFmpeg is stubbed whenever the worker
pipeline runs.  No network access or running ``breeze-server`` is required.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import json as json_module
import logging
import re
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import StudioConfig
from app.main import create_app
from app.pipeline import director as director_module
from app.pipeline import quality_gate as quality_gate_module
from app.pipeline.audio_post import SAMPLE_RATE
from app.pipeline.director import (
    ChapterDirector,
    _classify_voice_text,
    _coerce_voice,
    _gender_compatible,
    _parse_attributions_json,
    compute_segment_seed,
)
from app.pipeline.quality_gate import should_run_asr_check
from app.pipeline.splitter import compute_content_digest, extract_intact_spans
from app.pipeline.worker import StudioWorker
from app.providers.base import TtsProvider
from app.providers.breeze_cpp import RealtimePriorityGate, select_cfg_scale
from app.schemas import CastEntry
from app.store.cast_store import CastStore
from app.store.pack_store import PackStore
from app.store.voice_store import VoiceStore

BOOK_URL = "https://example.com/books/director-casting"
BOOK_HASH = hashlib.md5(BOOK_URL.encode("utf-8")).hexdigest()
SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "bake_default_voices.py"
)

# A three-voice library used by most director tests.
VOICE_NARRATOR = {
    "voice_id": "voice_narrator",
    "name": "旁白·沉稳男声",
    "description": "沉稳的旁白男声",
    "voice_type": "personal",
    "gender": "M",
    "ageGroup": "adult",
}
VOICE_MALE = {
    "voice_id": "voice_male",
    "name": "青年·沉稳男主",
    "description": "沉稳克制的青年男声",
    "voice_type": "personal",
    "gender": "M",
    "ageGroup": "adult",
}
VOICE_FEMALE = {
    "voice_id": "voice_female",
    "name": "御姐·清冷高傲",
    "description": "清冷疏离的成年女声",
    "voice_type": "personal",
    "gender": "F",
    "ageGroup": "adult",
}
CATALOG_VOICES = [VOICE_NARRATOR, VOICE_MALE, VOICE_FEMALE]


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def _fake_pcm(duration_ms: float = 3000.0, seed: int = 0) -> bytes:
    """Return deterministic s16le PCM."""
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    value = 1800 + (int(seed) % 11) * 97
    return value.to_bytes(2, "little", signed=True) * frames


def _llm_config(**overrides: Any) -> StudioConfig:
    values: dict[str, Any] = {
        "llm_base_url": "http://llm.local/v1",
        "llm_api_key": "test-key",
        "llm_model": "director-model",
        "llm_max_retries": 0,
    }
    values.update(overrides)
    return StudioConfig(**values)


def _config(tmp_path, **overrides: Any) -> StudioConfig:
    values: dict[str, Any] = {
        "data_dir": str(tmp_path / "data"),
        "voices_dir": str(tmp_path / "voices"),
        "seed_wavs_dir": str(tmp_path / "seed_wavs"),
        "chapter_title_announce": False,
        "max_quality_retries": 0,
    }
    values.update(overrides)
    return StudioConfig(**values)


def _write_catalog(config: StudioConfig, voices: list[dict[str, Any]]) -> None:
    voices_dir = config.resolved_voices_dir()
    voices_dir.mkdir(parents=True, exist_ok=True)
    payload = {"voices": [dict(voice) for voice in voices]}
    (voices_dir / "catalog_meta.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


class _StubLlmResponse:
    def __init__(self, content: str = "[]") -> None:
        self.status_code = 200
        self._content = content

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": {"content": self._content}}]}


def _llm_user_text(payload: dict[str, Any]) -> str:
    messages = payload.get("messages") or []
    if not messages:
        return ""
    return str(messages[-1].get("content") or "")


class _WindowedLlmClient:
    """Attribute the first window, then try to poison it from a later window."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self._first_quote: int | None = None

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        text = _llm_user_text(json or {})
        self.requests.append(text)
        if text.startswith("【上文衔接（只读"):
            # Malicious read-only window answer referencing the first window.
            quote = self._first_quote if self._first_quote is not None else 0
            items = [{"q": quote, "speaker": "恶意角色", "gender": "F"}]
            return _StubLlmResponse(json_module.dumps(items, ensure_ascii=False))
        quotes = [int(value) for value in re.findall(r"^\[Q(\d+)\]", text, re.M)]
        if quotes:
            self._first_quote = quotes[0]
            items = [
                {"q": quotes[0], "speaker": "一章角色", "gender": "M"},
            ]
        else:  # pragma: no cover - the first window always has one dialogue
            items = []
        return _StubLlmResponse(json_module.dumps(items, ensure_ascii=False))


class _TimeoutLlmClient:
    def __init__(self) -> None:
        self.calls = 0

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        self.calls += 1
        raise httpx.TimeoutException("llm timed out")


class _PartialLlmClient:
    """Fail the first (unprefixed) window, answer every overlap window."""

    def __init__(self) -> None:
        self.calls = 0

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        self.calls += 1
        text = _llm_user_text(json or {})
        if text.startswith("【上文衔接（只读"):
            return _StubLlmResponse("[]")
        raise httpx.TimeoutException("first window timed out")


class _GenderLlmClient:
    """Answer every numbered quote with one fixed gender."""

    def __init__(self, gender: str = "M") -> None:
        self.gender = gender
        self.requests: list[str] = []

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        text = _llm_user_text(json or {})
        self.requests.append(text)
        quotes = [int(value) for value in re.findall(r"^\[Q(\d+)\]", text, re.M)]
        items = [{"q": quote, "gender": self.gender} for quote in quotes]
        return _StubLlmResponse(json_module.dumps(items, ensure_ascii=False))


class _FakeProvider(TtsProvider):
    """Deterministic, offline provider with configurable upstream voices."""

    provider_name = "fake"

    def __init__(self, voices: list[dict[str, Any]] | None = None) -> None:
        self.voices = [dict(voice) for voice in (voices or [])]
        self.calls: list[dict[str, Any]] = []
        self.design_calls: list[dict[str, Any]] = []
        self.registered: list[dict[str, Any]] = []
        self.register_voice_result: dict[str, Any] = {"voice_id": "upstream_1"}

    async def health(self) -> dict[str, Any]:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict[str, Any]]:
        return [dict(voice) for voice in self.voices]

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
                "seed": seed,
            }
        )
        return _fake_pcm(3000.0, int(seed or 42))

    async def synthesize_design_pcm(
        self,
        text: str,
        voice_description: str,
        cfg_scale: float = 3.5,
        seed: int | None = None,
    ) -> bytes:
        self.design_calls.append(
            {
                "text": text,
                "voice_description": voice_description,
                "cfg_scale": cfg_scale,
                "seed": seed,
            }
        )
        return _fake_pcm(120.0, int(seed or 42))

    async def register_voice(
        self,
        name: str,
        ref_audio_wav: bytes,
        ref_text: str,
        description: str = "",
        metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self.registered.append(
            {
                "name": name,
                "ref_audio_wav": ref_audio_wav,
                "ref_text": ref_text,
                "description": description,
                "metadata": dict(metadata or {}),
            }
        )
        return {**self.register_voice_result, "name": name}


@pytest.fixture()
def fast_audio(monkeypatch):
    """Replace FFmpeg with deterministic in-memory containers."""

    def fake_postprocess(pcm, sample_rate=SAMPLE_RATE, bitrate="40k", ffmpeg_bin="", compression_level=5, **_kwargs):
        return b"OggS" + pcm

    def fake_decode(data, sample_rate=SAMPLE_RATE, ffmpeg_bin=""):
        return data[4:]

    monkeypatch.setattr(
        "app.pipeline.worker.postprocess_pcm_to_opus", fake_postprocess
    )
    monkeypatch.setattr("app.pipeline.worker.decode_audio_to_pcm", fake_decode)


def _new_worker(
    tmp_path,
    *,
    provider: _FakeProvider | None = None,
    catalog: list[dict[str, Any]] | None = None,
    **overrides: Any,
):
    config = _config(tmp_path, **overrides)
    _write_catalog(config, catalog if catalog is not None else CATALOG_VOICES)
    store = PackStore(config.resolved_data_dir())
    selected_provider = provider or _FakeProvider(CATALOG_VOICES)
    worker = StudioWorker(
        store,
        selected_provider,
        VoiceStore(config.resolved_voices_dir(), config.resolved_seed_wavs_dir()),
        RealtimePriorityGate(cooldown_sec=0.0),
        config,
        cast_store=CastStore(store.data_dir),
    )
    return config, store, selected_provider, worker


def _seed_book(store: PackStore, chapters: list[dict[str, Any]]) -> list[str]:
    entries: list[dict[str, Any]] = []
    digests: list[str] = []
    book_title = "导演选角测试书"
    for index, chapter in enumerate(chapters):
        title = str(chapter.get("title") or f"第 {index + 1} 章")
        paragraphs = [str(item) for item in chapter.get("paragraphs") or []]
        digest, includes_title = compute_content_digest(paragraphs, title)
        chapter_url = f"{BOOK_URL}/chapter/{index + 1}"
        store.save_source(
            BOOK_HASH,
            digest,
            {
                "schemaVersion": 2,
                "bookUrl": BOOK_URL,
                "bookTitle": book_title,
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
                "cast": list(chapter.get("cast") or []),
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
        "job_director_casting", BOOK_HASH, BOOK_URL, entries, book_title
    )
    return digests


def _dialogue_voice(manifest: dict[str, Any], speaker: str) -> str:
    matching = [
        segment
        for segment in manifest.get("segments") or []
        if segment.get("isDialogue") and segment.get("speaker") == speaker
    ]
    assert matching, f"missing dialogue segment for {speaker}"
    return str(matching[0].get("voiceId") or "")


async def _noop_sleep(*_args: Any, **_kwargs: Any) -> None:
    return None


# ---------------------------------------------------------------------------
# 1. Voice text classification
# ---------------------------------------------------------------------------
def test_classify_voice_text_does_not_confuse_female_with_male():
    assert _classify_voice_text("Alice", "warm female voice")[0] == "F"
    assert _classify_voice_text("woman narrator", "")[0] == "F"
    assert _classify_voice_text("gentleman", "")[0] == "M"

    gender, _age, _narrator = _classify_voice_text(
        "系统·冷静机械",
        "中性理性声线，冷静平稳的系统助手电子提示音风格，语调无情绪起伏，"
        "咬字极清晰，标准普通话。",
    )
    assert gender == "U"


# ---------------------------------------------------------------------------
# 2. Gender guard
# ---------------------------------------------------------------------------
def test_gender_guard_rejects_unknown_voice_for_known_gender():
    assert _gender_compatible("U", "M") is False
    assert _gender_compatible("U", "F") is False
    assert _gender_compatible("U", "M", allow_unknown=True) is True
    assert _gender_compatible("F", "M") is False

    voices = [
        {
            "voice_id": "voice_unknown",
            "name": "中性声线",
            "description": "中性的系统提示音",
            "voice_type": "personal",
            "gender": "U",
            "age": "adult",
        },
        dict(VOICE_FEMALE),
        dict(VOICE_NARRATOR),
        dict(VOICE_MALE),
    ]
    director = ChapterDirector(StudioConfig())
    spans, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=["他站在门口，周寒说道：“走吧。”"],
            available_voices=voices,
            book_cast=[CastEntry(name="周寒", gender="M")],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    dialogue = next(span for span in spans if span.is_dialogue)
    assert dialogue.voice_id == "voice_male"
    entry = next(item for item in cast if item.name == "周寒")
    assert entry.gender == "M"
    assert entry.voice_id == "voice_male"
    assert entry.voice_id != "voice_unknown"


# ---------------------------------------------------------------------------
# 3. Chapter majority vote
# ---------------------------------------------------------------------------
def test_director_majority_vote_overrides_single_misattributed_line():
    director = ChapterDirector(StudioConfig())
    paragraphs = [
        "她转身看向林凡，林凡说道：“你来了。”",
        "他站在门口，林凡说道：“外面有人。”",
        "他皱了皱眉，林凡说道：“别出声。”",
        "他握紧刀柄，林凡说道：“跟我走。”",
        "他点了点头，林凡说道：“出发。”",
    ]

    spans, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            book_cast=[CastEntry(name="林凡", gender="U")],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    dialogue = [span for span in spans if span.is_dialogue]
    assert len(dialogue) == 5
    assert all(span.speaker == "林凡" for span in dialogue)
    assert all(span.gender == "M" for span in dialogue)
    assert {span.voice_id for span in dialogue} == {"voice_male"}

    entry = next(item for item in cast if item.name == "林凡")
    assert entry.gender == "M"
    assert entry.voice_id == "voice_male"
    assert entry.lineCount == 5


# ---------------------------------------------------------------------------
# 4. Cross-chapter correction + persistence
# ---------------------------------------------------------------------------
def test_director_corrects_low_confidence_wrong_gender_across_chapters(
    tmp_path,
):
    voices = [dict(voice) for voice in CATALOG_VOICES]
    book_hash = "a" * 16

    rule_director = ChapterDirector(StudioConfig())
    rule_spans, rule_cast = asyncio.run(
        rule_director.direct_chapter(
            paragraphs=["她看了林凡一眼，林凡说道：“你来了。”"],
            available_voices=voices,
            book_cast=[CastEntry(name="林凡", gender="U")],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )
    rule_dialogue = next(span for span in rule_spans if span.is_dialogue)
    assert rule_dialogue.gender == "F"
    assert rule_dialogue.voice_id == "voice_female"

    rule_entry = next(item for item in rule_cast if item.name == "林凡")
    assert rule_entry.gender == "F"
    assert rule_entry.voice_id == "voice_female"
    assert rule_entry.lineCount == 1
    assert rule_entry.lockedByUser is False

    store = CastStore(tmp_path / "cast-data")
    store.save_cast(book_hash, rule_cast)

    llm_director = ChapterDirector(
        _llm_config(), http_client=_GenderLlmClient("M")
    )
    llm_spans, llm_cast = asyncio.run(
        llm_director.direct_chapter(
            paragraphs=[
                "她靠在窗边，林凡说道：“我回来了。”",
                "她抬起头，林凡说道：“别担心。”",
            ],
            available_voices=voices,
            book_cast=rule_cast,
            chapter_index=1,
            narrator_voice_id="voice_narrator",
        )
    )
    assert llm_director.last_director_mode == "llm"
    assert all(
        span.gender == "M"
        for span in llm_spans
        if span.is_dialogue
    )
    corrected = next(item for item in llm_cast if item.name == "林凡")
    assert corrected.gender == "M"
    assert corrected.voice_id == "voice_male"
    assert corrected.lineCount == 3

    merged = store.merge_cast(
        book_hash,
        llm_cast,
        valid_voice_ids={
            "voice_narrator",
            "voice_male",
            "voice_female",
        },
    )
    persisted = next(item for item in merged if item.name == "林凡")
    assert persisted.gender == "M"
    assert persisted.voice_id == "voice_male"
    assert persisted.voiceName == "青年·沉稳男主"
    assert persisted.lineCount == 3


# ---------------------------------------------------------------------------
# 5. Persona-aware voice picking beats defaultVoices
# ---------------------------------------------------------------------------
def test_director_prefers_pick_voice_over_default_voices_for_named_characters():
    voices = [
        dict(VOICE_NARRATOR),
        {
            "voice_id": "voice_cold",
            "name": "冷峻·清冷",
            "description": "清冷疏离的成年男声",
            "voice_type": "personal",
            "gender": "M",
            "age": "adult",
        },
        {
            "voice_id": "voice_lively",
            "name": "少年·活泼",
            "description": "活泼机灵的年轻男声",
            "voice_type": "personal",
            "gender": "M",
            "age": "youth",
        },
        {
            "voice_id": "voice_steady",
            "name": "大叔·沉稳",
            "description": "沉稳儒雅的中年男声",
            "voice_type": "personal",
            "gender": "M",
            "age": "adult",
        },
        {
            "voice_id": "voice_default_male",
            "name": "默认男声",
            "description": "系统默认男声",
            "voice_type": "default",
            "gender": "M",
            "age": "adult",
        },
    ]
    defaults = {
        "male": "voice_default_male",
        "female": "voice_default_male",
        "default": "voice_default_male",
    }
    director = ChapterDirector(StudioConfig())

    spans, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=[
                "周寒说道：“这里很冷。”",
                "林动说道：“我们快走吧！”",
                "苏沉说道：“稍安勿躁。”",
            ],
            available_voices=voices,
            book_cast=[
                CastEntry(name="周寒", gender="M", persona="清冷"),
                CastEntry(name="林动", gender="M", persona="活泼"),
                CastEntry(name="苏沉", gender="M", persona="沉稳"),
            ],
            default_voices=defaults,
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    by_speaker = {
        span.speaker: span.voice_id for span in spans if span.is_dialogue
    }
    assert by_speaker["周寒"] == "voice_cold"
    assert by_speaker["林动"] == "voice_lively"
    assert by_speaker["苏沉"] == "voice_steady"
    assert set(by_speaker.values()) == {
        "voice_cold",
        "voice_lively",
        "voice_steady",
    }
    assert "voice_default_male" not in by_speaker.values()


# ---------------------------------------------------------------------------
# 6. Casting roster
# ---------------------------------------------------------------------------
def test_casting_roster_excludes_narrator_and_balances_genders():
    raw_voices: list[dict[str, Any]] = [
        {
            "voice_id": "narrator_voice",
            "name": "旁白·说书人",
            "description": "旁白说书男声",
            "voice_type": "personal",
            "gender": "M",
            "age": "adult",
        }
    ]
    for index in range(14):
        raw_voices.append(
            {
                "voice_id": f"cast_m_{index:02d}",
                "name": f"男声角色{index:02d}",
                "description": "成年男声",
                "voice_type": "personal",
                "gender": "M",
                "age": "adult",
            }
        )
    for index in range(14):
        raw_voices.append(
            {
                "voice_id": f"cast_f_{index:02d}",
                "name": f"女声角色{index:02d}",
                "description": "成年女声",
                "voice_type": "personal",
                "gender": "F",
                "age": "adult",
            }
        )

    voices = [_coerce_voice(raw, index) for index, raw in enumerate(raw_voices)]
    roster = ChapterDirector(StudioConfig())._build_casting_roster(
        voices,
        narrator_id="narrator_voice",
        cast=[CastEntry(name="林凡", voice_id="cast_m_01")],
    )
    lines = [line for line in roster.splitlines() if line.strip()]

    assert "narrator_voice" not in {line.split("|")[0].strip("- ").strip() for line in lines}
    assert sum(1 for line in lines if "| 男 |" in line) == 14
    assert sum(1 for line in lines if "| 女 |" in line) == 14
    assert len(lines) == 28

    used_line = next(line for line in lines if line.startswith("- cast_m_01 "))
    assert used_line.endswith("[已用: 林凡]")


# ---------------------------------------------------------------------------
# 7. LLM window overlap
# ---------------------------------------------------------------------------
def test_llm_window_overlap_does_not_overwrite_previous_window():
    client = _WindowedLlmClient()
    director = ChapterDirector(_llm_config(), http_client=client)
    long_narration = "夜色沉沉，" + "风声" * 100
    paragraphs = ["周寒说道：“开始。”", *[long_narration for _ in range(40)]]

    spans, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    assert len(client.requests) >= 2
    overlap_texts = [
        text for text in client.requests if text.startswith("【上文衔接（只读")
    ]
    assert overlap_texts
    window_text = overlap_texts[0]
    lines = window_text.splitlines()
    body_start = next(
        index
        for index, line in enumerate(lines)
        if re.match(r"^\[[QN]\d+\]", line)
    )
    overlap_lines = lines[1:body_start]
    assert overlap_lines
    assert all(not re.match(r"^\[[QN]\d+\]", line) for line in overlap_lines)

    dialogue = next(span for span in spans if span.is_dialogue)
    assert dialogue.speaker == "一章角色"
    assert dialogue.speaker != "恶意角色"
    assert all(span.speaker != "恶意角色" for span in spans)


# ---------------------------------------------------------------------------
# 8. Truncated attribution array recovery
# ---------------------------------------------------------------------------
def test_parse_attributions_json_recovers_truncated_array():
    truncated = (
        '[{"q":0,"speaker":"甲","gender":"M"},'
        '{"q":1,"speaker":"乙","gender":"F"},'
        '{"q":2,"speaker":"丙","gen'
    )

    recovered = _parse_attributions_json(truncated)

    assert recovered == [
        {"q": 0, "speaker": "甲", "gender": "M"},
        {"q": 1, "speaker": "乙", "gender": "F"},
    ]
    assert _parse_attributions_json("not json at all") == []


# ---------------------------------------------------------------------------
# 9. Director mode observability + worker persistence
# ---------------------------------------------------------------------------
def test_director_mode_observable_and_logs_timeout_warning(
    tmp_path, fast_audio, monkeypatch, caplog
):
    monkeypatch.setattr(director_module.asyncio, "sleep", _noop_sleep)
    caplog.set_level(logging.WARNING)

    timeout_director = ChapterDirector(
        _llm_config(llm_max_retries=1), http_client=_TimeoutLlmClient()
    )
    asyncio.run(
        timeout_director.direct_chapter(
            paragraphs=["他推开门。", "“你终于来了。”"],
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            chapter_index=0,
        )
    )
    assert timeout_director.last_director_mode == "rule_fallback"
    messages = [record.getMessage() for record in caplog.records]
    assert any("LLM request failed" in message for message in messages)
    assert any("window failed" in message for message in messages)

    caplog.clear()
    long_narration = "夜色沉沉，" + "风声" * 100
    partial_director = ChapterDirector(
        _llm_config(llm_max_retries=1), http_client=_PartialLlmClient()
    )
    asyncio.run(
        partial_director.direct_chapter(
            paragraphs=[long_narration for _ in range(30)],
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            chapter_index=0,
        )
    )
    assert partial_director.last_director_mode == "llm_partial"
    assert any(
        record.levelno >= logging.WARNING for record in caplog.records
    )

    _config_value, store, _provider, worker = _new_worker(
        tmp_path,
        llm_base_url="http://llm.local/v1",
        llm_api_key="test-key",
        llm_model="director-model",
        llm_max_retries=1,
    )

    async def _always_timeout(self, *args, **kwargs):
        raise httpx.TimeoutException("llm timed out")

    monkeypatch.setattr(ChapterDirector, "_call_llm", _always_timeout)
    digests = _seed_book(
        store,
        [
            {
                "title": "第一章 超时",
                "paragraphs": ["他推开门。", "“你终于来了。”"],
            }
        ],
    )
    asyncio.run(worker.process_chapter(BOOK_HASH, digests[0]))

    plan = store.load_plan(BOOK_HASH, digests[0])
    manifest = store.load_manifest(BOOK_HASH, digests[0])
    assert plan is not None
    assert manifest is not None
    assert plan["directorMode"] == "rule_fallback"
    assert manifest["directorMode"] == "rule_fallback"


# ---------------------------------------------------------------------------
# 10. Worker merges upstream voices and keeps cast progress
# ---------------------------------------------------------------------------
def test_worker_merges_provider_voices_and_preserves_cast_progress(
    tmp_path, fast_audio
):
    upstream_voices = [
        {
            "voice_id": "up_male_steady",
            "name": "上游·沉稳男声",
            "description": "沉稳厚实的成年男声",
            "voice_type": "personal",
            "gender": "M",
            "age": "adult",
        },
        {
            "voice_id": "up_male_cold",
            "name": "上游·冷峻男声",
            "description": "冷峻疏离的青年男声",
            "voice_type": "personal",
            "gender": "M",
            "age": "youth",
        },
        {
            "voice_id": "up_female_warm",
            "name": "上游·温柔女声",
            "description": "温柔清澈的成年女声",
            "voice_type": "personal",
            "gender": "F",
            "age": "adult",
        },
        {
            "voice_id": "up_female_lively",
            "name": "上游·活泼女声",
            "description": "活泼机灵的少女女声",
            "voice_type": "personal",
            "gender": "F",
            "age": "youth",
        },
    ]
    catalog = [
        {
            "voice_id": "local_narrator",
            "name": "本地旁白",
            "description": "沉稳的男声旁白",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        }
    ]
    provider = _FakeProvider(upstream_voices)
    _config_value, store, _provider, worker = _new_worker(
        tmp_path, provider=provider, catalog=catalog
    )

    stale_snapshot = CastEntry(
        name="周寒",
        gender="U",
        voice_id="",
        voiceName="",
        lockedByUser=False,
        lineCount=0,
        lastSeenChapterIndex=-1,
    ).model_dump()
    new_lock = CastEntry(
        name="林晚",
        gender="M",
        voice_id="up_male_cold",
        voiceName="上游·冷峻男声",
        lockedByUser=True,
        lineCount=0,
        lastSeenChapterIndex=-1,
    ).model_dump()

    digests = _seed_book(
        store,
        [
            {
                "title": "第一章 初见",
                "paragraphs": [
                    "他站在门口，周寒说道：“你来了。”",
                    "她坐在灯下，苏婉说道：“我等你很久了。”",
                ],
                "cast": [],
            },
            {
                "title": "第二章 夜探",
                "paragraphs": [
                    "他站在门口，周寒说道：“外面有人。”",
                    "她坐在灯下，苏婉说道：“小心些。”",
                    "他抬起头，林晚说道：“交给我。”",
                ],
                # The stale snapshot predates chapter 1; the lock is brand new.
                "cast": [stale_snapshot, new_lock],
            },
        ],
    )

    upstream_ids = {voice["voice_id"] for voice in upstream_voices}
    catalog_ids = {voice["voice_id"] for voice in catalog}

    asyncio.run(worker.process_chapter(BOOK_HASH, digests[0]))
    first_manifest = store.load_manifest(BOOK_HASH, digests[0])
    assert first_manifest is not None
    zhou_first = _dialogue_voice(first_manifest, "周寒")
    su_first = _dialogue_voice(first_manifest, "苏婉")
    assert zhou_first in upstream_ids
    assert su_first in upstream_ids
    assert zhou_first not in catalog_ids
    assert su_first not in catalog_ids
    assert zhou_first != su_first

    cast_after_first = {
        entry.name: entry for entry in worker.cast_store.load_cast(BOOK_HASH)
    }
    assert cast_after_first["周寒"].voice_id == zhou_first
    assert cast_after_first["周寒"].lineCount == 1
    assert cast_after_first["苏婉"].voice_id == su_first

    asyncio.run(worker.process_chapter(BOOK_HASH, digests[1]))
    second_manifest = store.load_manifest(BOOK_HASH, digests[1])
    assert second_manifest is not None
    zhou_second = _dialogue_voice(second_manifest, "周寒")
    su_second = _dialogue_voice(second_manifest, "苏婉")
    lin_second = _dialogue_voice(second_manifest, "林晚")

    # The stale pre-chapter-1 snapshot must not roll back learned voices.
    assert zhou_second == zhou_first
    assert su_second == su_first
    assert zhou_second in upstream_ids
    assert su_second in upstream_ids
    # A genuinely new user lock still merges and takes effect.
    assert lin_second == "up_male_cold"

    cast_after_second = {
        entry.name: entry for entry in worker.cast_store.load_cast(BOOK_HASH)
    }
    assert cast_after_second["周寒"].voice_id == zhou_first
    assert cast_after_second["周寒"].lineCount >= 2
    assert cast_after_second["苏婉"].voice_id == su_first
    assert cast_after_second["林晚"].voice_id == "up_male_cold"
    assert cast_after_second["林晚"].lockedByUser is True


# ---------------------------------------------------------------------------
# 11. Baking uses the upstream registered voice id
# ---------------------------------------------------------------------------
def test_bake_voice_uses_upstream_registered_voice_id(tmp_path):
    provider = _FakeProvider(CATALOG_VOICES)
    provider.register_voice_result = {"voice_id": "upstream_baked_77"}
    config = _config(tmp_path)
    _write_catalog(config, CATALOG_VOICES)
    app = create_app(config=config, provider=provider, start_worker=False)

    with TestClient(app) as client:
        response = client.post(
            "/api/studio/voices/bake",
            json={
                "voice_id": "char_requested",
                "name": "烘焙上游音色",
                "description": "低沉的中文男声",
                "sample_text": "这是样音。",
                "gender": "M",
                "age": "adult",
                "cfg_scale": 3.5,
                "seed": 42,
                "save": True,
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["saved"] is True
    assert body["voice_id"] == provider.register_voice_result["voice_id"]
    assert provider.registered[-1]["name"] == "烘焙上游音色"

    catalog_path = config.resolved_voices_dir() / "catalog_meta.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    saved = {entry["voice_id"]: entry for entry in catalog["voices"]}
    assert body["voice_id"] in saved
    assert "char_requested" not in saved
    entry = saved[body["voice_id"]]
    assert entry["voice_type"] == "personal"
    assert entry["gender"] == "M"
    assert entry["preview_id"] == body["preview_id"]


# ---------------------------------------------------------------------------
# 12. bake_default_voices.py presets and name dedup
# ---------------------------------------------------------------------------
def _load_bake_script():
    spec = importlib.util.spec_from_file_location(
        "bake_default_voices_under_test", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _ScriptResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _ScriptClient:
    """Just enough of ``httpx.Client`` for ``run_bake`` to skip existing names."""

    def __init__(self, voices: list[dict[str, Any]]) -> None:
        self.voices = voices
        self.posts: list[dict[str, Any]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False

    def get(self, _path: str) -> _ScriptResponse:
        return _ScriptResponse({"voices": self.voices})

    def post(self, _path: str, json=None) -> _ScriptResponse:  # noqa: A002
        payload = dict(json or {})
        self.posts.append(payload)
        voice_id = str(payload.get("voice_id") or "unexpected")
        # Mirror the upstream registration so ``run_bake`` can verify it.
        self.voices.append(
            {
                "voice_id": voice_id,
                "name": payload.get("name", ""),
                "gender": payload.get("gender", ""),
                "age": payload.get("age", ""),
            }
        )
        return _ScriptResponse({"voice_id": voice_id, "saved": True})


def test_bake_default_voices_script_presets_and_dedup(monkeypatch, capsys):
    module = _load_bake_script()
    presets = module.DEFAULT_VOICES

    assert len(presets) == 36
    assert len({preset.voice_id for preset in presets}) == 36
    assert len({preset.name for preset in presets}) == 36
    assert len({preset.seed for preset in presets}) == 36

    new_voice_ids = {
        "char_m_elder_stern",
        "char_m_elder_sly",
        "char_m_youth_arrogant",
        "char_f_youth_cold",
        "char_f_adult_warm_sister",
        "char_f_elder_stern",
    }
    assert new_voice_ids <= {preset.voice_id for preset in presets}

    last_preset = presets[-1]
    assert presets[23].voice_id == "char_u_system_ai"
    assert last_preset.voice_id == "char_m_humor_pal"
    gender, _age, _narrator = _classify_voice_text(
        presets[23].name, presets[23].description
    )
    assert gender == "U"

    # Only narrators are flagged and every preset carries structured tags.
    for preset in presets:
        assert preset.tags, f"missing tags: {preset.voice_id}"
        assert preset.is_narrator is (
            preset.voice_id.startswith("narr_") or preset.category == "narrator"
        )

    # Every sample line needs natural Chinese punctuation and a tight length.
    for preset in presets:
        text = preset.sample_text
        assert 28 <= len(text) <= 42, f"{preset.voice_id}: {len(text)} chars"
        assert "，" in text, f"{preset.voice_id}: missing comma"
        assert text.endswith(("。", "！", "？")), f"{preset.voice_id}: bad ending"

    # Fixed metadata and the six new voices must classify as declared.
    for preset in presets:
        if (
            preset.voice_id != "char_m_adult_gentle"
            and preset.voice_id not in new_voice_ids
        ):
            continue
        classified_gender, classified_age, _narrator = _classify_voice_text(
            preset.name, preset.description
        )
        assert (classified_gender, classified_age) == (preset.gender, preset.age)

    # Same display name with a different upstream voice id is still a duplicate.
    existing = [{"voice_id": "upstream_other_id", "name": last_preset.name}]
    assert module.find_voice(existing, last_preset) is existing[0]

    # Default (no --force) dedup skips every already-baked preset by name.
    existing_all = [
        {
            "voice_id": f"upstream_registered_{index}",
            "name": preset.name,
            "gender": preset.gender,
            "age": preset.age,
        }
        for index, preset in enumerate(presets)
    ]
    fake_client = _ScriptClient(existing_all)
    monkeypatch.setattr(
        module, "_new_client", lambda _args, _timeout: fake_client
    )
    args = argparse.Namespace(
        studio_url=module.DEFAULT_STUDIO_URL,
        token="",
        cfg_scale=module.DEFAULT_CFG_SCALE,
        only="",
        force=False,
        dry_run=False,
    )

    result = module.run_bake(args, presets)

    assert result == 0
    assert fake_client.posts == []
    output = capsys.readouterr().out
    assert "跳过已存在" in output
    assert "成功 0 个，跳过 36 个" in output

    # A small --force run still sends structured tags / is_narrator upstream.
    force_client = _ScriptClient([])
    monkeypatch.setattr(
        module, "_new_client", lambda _args, _timeout: force_client
    )
    force_args = argparse.Namespace(
        studio_url=module.DEFAULT_STUDIO_URL,
        token="",
        cfg_scale=module.DEFAULT_CFG_SCALE,
        only="char_m_elder_stern",
        force=True,
        dry_run=False,
    )
    selected = module.select_voices(presets, force_args.only)
    assert [preset.voice_id for preset in selected] == ["char_m_elder_stern"]

    result = module.run_bake(force_args, selected)

    assert result == 0
    assert len(force_client.posts) == 1
    payload = force_client.posts[0]
    assert payload["voice_id"] == "char_m_elder_stern"
    assert isinstance(payload["tags"], list)
    assert payload["tags"] == ["威严", "洪亮", "强势", "长辈", "宗主"]
    assert payload["is_narrator"] is False


# ---------------------------------------------------------------------------
# 13. Unclosed trailing quote introduced by a speech cue
# ---------------------------------------------------------------------------
def test_unclosed_trailing_quote_with_speech_cue_parsed_as_dialogue():
    paragraph = "赤血童子问：“破晓道友，我有赤剑，我觉得我不仅可以挡住鬼修的印记。"

    spans = extract_intact_spans([paragraph])
    dialogue = [span for span in spans if span.is_dialogue]
    assert len(dialogue) == 1
    assert dialogue[0].text.startswith("“")
    assert dialogue[0].close_end_utf16 == len(paragraph)

    director = ChapterDirector(StudioConfig())
    directed, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=[paragraph],
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )
    directed_dialogue = [span for span in directed if span.is_dialogue]
    assert len(directed_dialogue) == 1
    assert directed_dialogue[0].speaker == "赤血童子"
    assert directed_dialogue[0].speaker != "旁白"
    assert any(entry.name == "赤血童子" for entry in cast)

    # An isolated opening quote without a speech cue must stay narration and
    # must not be sliced off as a bogus dialogue span.
    isolated = ["窗外突然闪过“一道寒光"]
    isolated_spans = extract_intact_spans(isolated)
    assert isolated_spans
    assert all(not span.is_dialogue for span in isolated_spans)

    isolated_directed, _ = asyncio.run(
        director.direct_chapter(
            paragraphs=isolated,
            chapter_index=1,
            narrator_voice_id="voice_narrator",
        )
    )
    assert isolated_directed
    assert all(not span.is_dialogue for span in isolated_directed)
    assert all(span.speaker == "旁白" for span in isolated_directed)


# ---------------------------------------------------------------------------
# 14. Speech verbs ending in 回答 / 回道 keep the full name
# ---------------------------------------------------------------------------
def test_speech_verb_extracts_speaker_without_trailing_hui_character():
    paragraphs = ["萧筱默回答：“那位大佬说。”", "萧筱默回道：“走吧。”"]

    director = ChapterDirector(StudioConfig())
    directed, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )
    speakers = [span.speaker for span in directed if span.is_dialogue]
    assert speakers == ["萧筱默", "萧筱默"]
    assert "萧筱默回" not in speakers
    assert any(entry.name == "萧筱默" for entry in cast)


# ---------------------------------------------------------------------------
# 15. Youth female characters spread over the adult voice pool
# ---------------------------------------------------------------------------
def test_pick_voice_spreads_youth_females_across_adult_voices():
    raw_voices = [
        {
            "voice_id": "fy_lively",
            "name": "少女·活泼",
            "description": "活泼机灵的少女声线",
            "voice_type": "personal",
            "gender": "F",
            "ageGroup": "youth",
        },
        {
            "voice_id": "fy_cold",
            "name": "少女·清冷",
            "description": "清冷疏离的少女声线",
            "voice_type": "personal",
            "gender": "F",
            "ageGroup": "youth",
        },
        {
            "voice_id": "fa_gentle",
            "name": "御姐·温柔",
            "description": "温柔亲切的成年女声",
            "voice_type": "personal",
            "gender": "F",
            "ageGroup": "adult",
        },
        {
            "voice_id": "fa_cold",
            "name": "御姐·清冷",
            "description": "清冷高冷的成年女声",
            "voice_type": "personal",
            "gender": "F",
            "ageGroup": "adult",
        },
        {
            "voice_id": "fa_proud",
            "name": "御姐·高傲",
            "description": "高傲强势的成年女声",
            "voice_type": "personal",
            "gender": "F",
            "ageGroup": "adult",
        },
    ]
    adult_ids = {"fa_gentle", "fa_cold", "fa_proud"}
    voices = [_coerce_voice(raw, index) for index, raw in enumerate(raw_voices)]
    assert all(voice is not None for voice in voices)

    director = ChapterDirector(StudioConfig())
    used_counts: dict[str, int] = {}
    picked: list[str] = []
    for persona in ("活泼", "清冷", "温柔", ""):
        voice = director._pick_voice(
            voices,
            gender="F",
            age_group="youth",
            persona=persona,
            used_counts=used_counts,
            narrator_id="voice_narrator",
        )
        picked.append(voice.voice_id)
        used_counts[voice.voice_id] = used_counts.get(voice.voice_id, 0) + 1

    assert len(picked) == 4
    assert len(set(picked)) == 4
    # Only two youth voices exist, so a successful spread must reach adult ones.
    assert len(adult_ids & set(picked)) >= 2


# ---------------------------------------------------------------------------
# 16. Reset-unlocked cast API
# ---------------------------------------------------------------------------
def test_reset_unlocked_cast_api_clears_unlocked_voices_and_placeholders(tmp_path):
    config = _config(tmp_path)
    cast_store = CastStore(config.resolved_data_dir())
    book_hash = "c" * 16
    cast_store.save_cast(
        book_hash,
        [
            CastEntry(
                name="锁定角色",
                gender="F",
                voice_id="voice_locked",
                voiceName="锁定音色",
                lockedByUser=True,
            ),
            CastEntry(
                name="未锁定角色",
                gender="M",
                voice_id="voice_old",
                voiceName="旧音色",
                lockedByUser=False,
            ),
            CastEntry(
                name="人物对白",
                gender="U",
                voice_id="voice_placeholder",
                voiceName="占位音色",
                lockedByUser=False,
            ),
        ],
    )

    app = create_app(config=config, start_worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/api/studio/books/{book_hash}/cast/reset-unlocked"
        )

    assert response.status_code == 200, response.text
    payload = {entry["name"]: entry for entry in response.json()["cast"]}
    assert "人物对白" not in payload

    locked = payload["锁定角色"]
    assert locked["voice_id"] == "voice_locked"
    assert locked["voiceName"] == "锁定音色"
    assert locked["lockedByUser"] is True

    unlocked = payload["未锁定角色"]
    assert unlocked["voice_id"] == ""
    assert unlocked["voiceName"] == ""

    persisted = {entry.name: entry for entry in cast_store.load_cast(book_hash)}
    assert "人物对白" not in persisted
    assert persisted["未锁定角色"].voice_id == ""
    assert persisted["锁定角色"].voice_id == "voice_locked"


# ---------------------------------------------------------------------------
# Batch 1 helpers: Stage A / Stage B request routers
# ---------------------------------------------------------------------------
def _llm_system_text(payload: dict[str, Any]) -> str:
    messages = payload.get("messages") or []
    if not messages:
        return ""
    return str(messages[0].get("content") or "")


def _is_stage_a_request(payload: dict[str, Any]) -> bool:
    return '"characters"' in _llm_system_text(payload)


class _StatusLlmResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text

    def json(self) -> dict[str, Any]:
        return {"error": {"message": self.text}}


class _AliasMergeLlmClient:
    """Stage A canonicalises 李青君/青君; every window answers with the alias."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        payload = dict(json or {})
        self.requests.append(payload)
        if _is_stage_a_request(payload):
            characters = {
                "characters": [
                    {
                        "name": "李青君",
                        "aliases": ["青君"],
                        "gender": "M",
                        "gender_confidence": 0.93,
                        "gender_evidence": "他/少年",
                        "age": "youth",
                        "persona": "清冷少年",
                        "persona_tags": ["清冷"],
                        "is_minor": False,
                        "voice_id": "",
                    }
                ]
            }
            return _StubLlmResponse(
                json_module.dumps(characters, ensure_ascii=False)
            )
        quotes = [
            int(value)
            for value in re.findall(r"^\[Q(\d+)\]", _llm_user_text(payload), re.M)
        ]
        items = [
            {
                "q": quote,
                "is_dialogue": True,
                "speaker": "青君",
                "gender": "M",
                "age": "youth",
                "emotion": "",
            }
            for quote in quotes
        ]
        return _StubLlmResponse(json_module.dumps({"items": items}, ensure_ascii=False))


class _StageAFailingLlmClient:
    """Stage A always times out; Stage B still attributes two male roles."""

    def __init__(self) -> None:
        self.stage_a_calls = 0
        self.stage_b_calls = 0

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        payload = dict(json or {})
        if _is_stage_a_request(payload):
            self.stage_a_calls += 1
            raise httpx.TimeoutException("stage a timed out")
        self.stage_b_calls += 1
        quotes = [
            int(value)
            for value in re.findall(r"^\[Q(\d+)\]", _llm_user_text(payload), re.M)
        ]
        items = []
        for order, quote in enumerate(quotes):
            items.append(
                {
                    "q": quote,
                    "is_dialogue": True,
                    "speaker": f"角色{order}",
                    "gender": "M",
                    "age": "youth",
                    "emotion": "",
                }
            )
        return _StubLlmResponse(json_module.dumps({"items": items}, ensure_ascii=False))


class _EmphasisLlmClient:
    """One emphasis quote plus one explicit narration quote in a window."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        payload = dict(json or {})
        self.requests.append(payload)
        if _is_stage_a_request(payload):
            characters = {
                "characters": [
                    {
                        "name": "张三",
                        "aliases": [],
                        "gender": "M",
                        "age": "adult",
                        "persona": "沉稳",
                        "is_minor": False,
                    }
                ]
            }
            return _StubLlmResponse(
                json_module.dumps(characters, ensure_ascii=False)
            )
        quotes = [
            int(value)
            for value in re.findall(r"^\[Q(\d+)\]", _llm_user_text(payload), re.M)
        ]
        items = []
        for order, quote in enumerate(quotes):
            if order == 0:
                items.append(
                    {
                        "q": quote,
                        "is_dialogue": False,
                        "speaker": "强调",
                        "emotion": "",
                    }
                )
            elif order == 1:
                items.append(
                    {
                        "q": quote,
                        "isDialogue": True,
                        "speaker": "叙述",
                        "emotion": "",
                    }
                )
            else:
                items.append(
                    {
                        "q": quote,
                        "is_dialogue": True,
                        "speaker": "张三",
                        "gender": "M",
                        "age": "adult",
                        "emotion": "",
                    }
                )
        return _StubLlmResponse(json_module.dumps({"items": items}, ensure_ascii=False))


class _TruncatedThenGapFillClient:
    """Return a truncated Stage B payload, then complete it via gap-fill."""

    def __init__(self) -> None:
        self.stage_b_calls = 0
        self.gap_fill_calls = 0

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        payload = dict(json or {})
        if _is_stage_a_request(payload):
            characters = {
                "characters": [
                    {"name": "张三", "gender": "M", "age": "adult"},
                    {"name": "李四", "gender": "F", "age": "adult"},
                ]
            }
            return _StubLlmResponse(
                json_module.dumps(characters, ensure_ascii=False)
            )
        text = _llm_user_text(payload)
        quotes = [int(value) for value in re.findall(r"^\[Q(\d+)\]", text, re.M)]
        if text.startswith("【补查任务"):
            self.gap_fill_calls += 1
            items = [
                {
                    "q": quote,
                    "is_dialogue": True,
                    "speaker": "李四",
                    "gender": "F",
                    "emotion": "",
                }
                for quote in quotes
            ]
            return _StubLlmResponse(
                json_module.dumps({"items": items}, ensure_ascii=False)
            )
        self.stage_b_calls += 1
        first = quotes[0]
        second = quotes[1]
        truncated = (
            '{"items":[{"q":%d,"is_dialogue":true,"speaker":"张三",'
            '"gender":"M","emotion":""},{"q":%d,"is_dialogue":true,'
            '"speaker":"李四","gen' % (first, second)
        )
        return _StubLlmResponse(truncated)


class _ResponseFormatFallbackClient:
    """Reject response_format with HTTP 400 once, then answer normally."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        payload = dict(json or {})
        self.requests.append(payload)
        if "response_format" in payload:
            return _StatusLlmResponse(400, "response_format is not supported")
        if _is_stage_a_request(payload):
            characters = {
                "characters": [
                    {"name": "张三", "gender": "M", "age": "adult"},
                    {"name": "李四", "gender": "F", "age": "adult"},
                ]
            }
            return _StubLlmResponse(
                json_module.dumps(characters, ensure_ascii=False)
            )
        quotes = [
            int(value)
            for value in re.findall(r"^\[Q(\d+)\]", _llm_user_text(payload), re.M)
        ]
        items = [
            {
                "q": quote,
                "is_dialogue": True,
                "speaker": "张三" if order == 0 else "李四",
                "gender": "M" if order == 0 else "F",
                "emotion": "",
            }
            for order, quote in enumerate(quotes)
        ]
        return _StubLlmResponse(json_module.dumps({"items": items}, ensure_ascii=False))


# ---------------------------------------------------------------------------
# T3. Stage A merges aliases across windows and historical split cast entries
# ---------------------------------------------------------------------------
def test_stage_a_alias_merging_across_windows_and_existing_cast():
    client = _AliasMergeLlmClient()
    director = ChapterDirector(_llm_config(), http_client=client)
    book_cast = [
        CastEntry(
            name="李青君",
            gender="M",
            voice_id="",
            lineCount=3,
            lastSeenChapterIndex=2,
        ),
        CastEntry(
            name="青君",
            gender="M",
            voice_id="voice_male",
            voiceName="青年·沉稳男主",
            lockedByUser=True,
            lineCount=5,
            lastSeenChapterIndex=4,
        ),
    ]
    paragraphs = [
        "李青君说道：“第一句。”",
        "夜色沉沉，" + "风声" * 1400,
        "青君说道：“第二句。”",
    ]

    spans, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            book_cast=book_cast,
            chapter_index=7,
            narrator_voice_id="voice_narrator",
        )
    )

    assert director.last_director_mode == "llm"
    dialogue = [span for span in spans if span.is_dialogue]
    assert len(dialogue) == 2
    assert {span.speaker for span in dialogue} == {"李青君"}
    assert all(span.voice_id == "voice_male" for span in dialogue)

    entries = [entry for entry in cast if "青君" in entry.name]
    assert len(entries) == 1
    merged = entries[0]
    assert merged.name == "李青君"
    assert "青君" in merged.aliases
    assert merged.lineCount == 10
    assert merged.lockedByUser is True
    assert merged.lastSeenChapterIndex == 7
    assert merged.voice_id == "voice_male"

    stage_b_systems = [
        _llm_system_text(payload)
        for payload in client.requests
        if not _is_stage_a_request(payload)
    ]
    assert stage_b_systems
    assert all("本章出场角色表" in text for text in stage_b_systems)
    assert all("李青君" in text and "voice_male" in text for text in stage_b_systems)
    # Multiple Stage B windows were exercised.
    assert len(stage_b_systems) >= 2


# ---------------------------------------------------------------------------
# T4. Stage A failure degrades to Stage B and casting stays mutually exclusive
# ---------------------------------------------------------------------------
def test_stage_a_failure_falls_back_to_stage_b_with_mutex(caplog):
    caplog.set_level(logging.WARNING)
    client = _StageAFailingLlmClient()
    director = ChapterDirector(_llm_config(), http_client=client)
    voices = [
        dict(VOICE_NARRATOR),
        dict(VOICE_MALE),
        {
            "voice_id": "voice_male_2",
            "name": "青年·清朗",
            "description": "清朗的青年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
        {
            "voice_id": "voice_male_3",
            "name": "大叔·厚实",
            "description": "厚实沉稳的成年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
    ]

    spans, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=["甲说道：“一。”", "乙说道：“二。”"],
            available_voices=voices,
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    assert client.stage_a_calls == 1
    assert client.stage_b_calls >= 1
    assert any(
        "Stage A" in record.getMessage() for record in caplog.records
    )
    assert director.last_director_mode == "llm"

    dialogue = [span for span in spans if span.is_dialogue]
    assert {span.speaker for span in dialogue} == {"角色0", "角色1"}
    voice_ids = [span.voice_id for span in dialogue]
    assert all(voice_ids)
    assert len(set(voice_ids)) == len(voice_ids)
    assert "voice_narrator" not in voice_ids


# ---------------------------------------------------------------------------
# T5. Emphasis / narration quotes revert while keeping every UTF-16 offset
# ---------------------------------------------------------------------------
def test_non_dialogue_emphasis_quotes_revert_to_narrator_preserving_utf16():
    paragraphs = [
        "他提高声音：“这就是命！”",
        "“谁能想到呢。”",
        "张三说道：“走吧。”",
    ]
    intact = extract_intact_spans(paragraphs)
    original = {
        span.text: (
            span.open_offset_utf16,
            span.inner_start_utf16,
            span.inner_end_utf16,
            span.close_end_utf16,
            span.text,
        )
        for span in intact
    }

    client = _EmphasisLlmClient()
    director = ChapterDirector(_llm_config(), http_client=client)
    spans, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    emphasis_texts = {"“这就是命！”", "“谁能想到呢。”"}
    reverted = [
        span
        for span in spans
        if span.text in emphasis_texts
    ]
    assert len(reverted) == 2
    for span in reverted:
        assert span.is_dialogue is False
        assert span.speaker == "旁白"
        assert span.gender == "U"
        assert span.voice_id == "voice_narrator"
        assert original[span.text] == (
            span.open_offset_utf16,
            span.inner_start_utf16,
            span.inner_end_utf16,
            span.close_end_utf16,
            span.text,
        )

    dialogue = [span for span in spans if span.is_dialogue]
    assert len(dialogue) == 1
    assert dialogue[0].speaker == "张三"
    assert dialogue[0].voice_id == "voice_male"
    assert any(entry.name == "张三" for entry in cast)


# ---------------------------------------------------------------------------
# T6. A truncated Stage B window is recovered by one gap-fill request
# ---------------------------------------------------------------------------
def test_truncated_window_triggers_gap_fill_retry():
    client = _TruncatedThenGapFillClient()
    director = ChapterDirector(_llm_config(), http_client=client)
    spans, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=["张三说道：“一。”", "李四说道：“二。”"],
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    assert client.stage_b_calls >= 1
    assert client.gap_fill_calls == 1
    assert director.last_director_mode == "llm"
    dialogue = [span for span in spans if span.is_dialogue]
    assert {span.speaker for span in dialogue} == {"张三", "李四"}
    assert len({span.voice_id for span in dialogue}) == 2


# ---------------------------------------------------------------------------
# T7. JSON object response_format is requested and 400 falls back once
# ---------------------------------------------------------------------------
def test_json_object_response_format_and_400_fallback():
    client = _ResponseFormatFallbackClient()
    director = ChapterDirector(_llm_config(), http_client=client)
    spans, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=["张三说道：“一。”", "李四说道：“二。”"],
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    assert director.last_director_mode == "llm"
    dialogue = [span for span in spans if span.is_dialogue]
    assert {span.speaker for span in dialogue} == {"张三", "李四"}

    with_format = [
        payload for payload in client.requests if "response_format" in payload
    ]
    without_format = [
        payload for payload in client.requests if "response_format" not in payload
    ]
    assert len(with_format) >= 2
    assert without_format
    assert all(
        payload["response_format"] == {"type": "json_object"}
        for payload in with_format
    )

    stage_a = [payload for payload in without_format if _is_stage_a_request(payload)]
    stage_b = [
        payload for payload in without_format if not _is_stage_a_request(payload)
    ]
    assert stage_a and stage_b
    assert all(payload["max_tokens"] == 2048 for payload in stage_a)
    assert all(payload["max_tokens"] == 4096 for payload in stage_b)
    assert all("JSON" in _llm_system_text(payload) for payload in without_format)


# ---------------------------------------------------------------------------
# T1. New characters in one chapter never share a voice
# ---------------------------------------------------------------------------
def test_same_chapter_new_characters_never_share_voice():
    voices = [
        dict(VOICE_NARRATOR),
        {
            "voice_id": "f_voice_1",
            "name": "御姐·清冷",
            "description": "清冷高傲的成年女声",
            "voice_type": "personal",
            "gender": "F",
            "ageGroup": "adult",
        },
        {
            "voice_id": "f_voice_2",
            "name": "佳人·温柔",
            "description": "温柔亲切的成年女声",
            "voice_type": "personal",
            "gender": "F",
            "ageGroup": "adult",
        },
        {
            "voice_id": "f_voice_3",
            "name": "干练·成熟",
            "description": "干练成熟的成年女声",
            "voice_type": "personal",
            "gender": "F",
            "ageGroup": "adult",
        },
    ]
    paragraphs = [
        "她站在门口，苏婉说道：“你来了。”",
        "她坐在灯下，林晚说道：“我等你很久了。”",
        "她抬起头，顾晴说道：“小心些。”",
    ]

    spans, cast = asyncio.run(
        ChapterDirector(StudioConfig()).direct_chapter(
            paragraphs=paragraphs,
            available_voices=voices,
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    dialogue = [span for span in spans if span.is_dialogue]
    assert len(dialogue) == 3
    voice_ids = [span.voice_id for span in dialogue]
    assert all(voice_ids)
    assert len(set(voice_ids)) == 3
    assert "voice_narrator" not in voice_ids

    entry_ids = [
        entry.voice_id
        for entry in cast
        if entry.name in {"苏婉", "林晚", "顾晴"}
    ]
    assert len(entry_ids) == 3
    assert len(set(entry_ids)) == 3


# ---------------------------------------------------------------------------
# T2. An LLM suggestion already used in this chapter is rejected
# ---------------------------------------------------------------------------
class _SameVoiceLlmClient:
    """Stage A fails; Stage B suggests the same male voice for both roles."""

    def __init__(self) -> None:
        self.stage_b_calls = 0

    async def post(self, url, json=None, headers=None):  # noqa: A002
        payload = dict(json or {})
        if _is_stage_a_request(payload):
            raise httpx.TimeoutException("stage a timed out")
        self.stage_b_calls += 1
        quotes = [
            int(value)
            for value in re.findall(r"^\[Q(\d+)\]", _llm_user_text(payload), re.M)
        ]
        items = [
            {
                "q": quote,
                "is_dialogue": True,
                "speaker": f"角色{order}",
                "gender": "M",
                "age": "adult",
                "persona": "",
                "voice_id": "voice_male",
            }
            for order, quote in enumerate(quotes)
        ]
        return _StubLlmResponse(
            json_module.dumps({"items": items}, ensure_ascii=False)
        )


def test_llm_suggestion_rejected_when_used_in_same_chapter():
    client = _SameVoiceLlmClient()
    director = ChapterDirector(_llm_config(), http_client=client)
    voices = [
        dict(VOICE_NARRATOR),
        dict(VOICE_MALE),
        {
            "voice_id": "voice_male_2",
            "name": "青年·清朗",
            "description": "清朗的青年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
    ]

    spans, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=["甲说道：“一。”", "乙说道：“二。”"],
            available_voices=voices,
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    assert director.last_director_mode == "llm"
    assert client.stage_b_calls >= 1
    dialogue = [span for span in spans if span.is_dialogue]
    voice_ids = [span.voice_id for span in dialogue]
    assert len(voice_ids) == 2
    assert len(set(voice_ids)) == 2
    # The suggestion is honoured exactly once; the second role is recast.
    assert voice_ids.count("voice_male") == 1


# ---------------------------------------------------------------------------
# T8. Non-system unknown-gender roles never get the system AI voice
# ---------------------------------------------------------------------------
def test_non_system_unknown_gender_never_gets_system_ai_voice():
    system_voice = {
        "voice_id": "char_u_system_ai",
        "name": "系统·冷静机械",
        "description": "冷静平稳的系统助手电子提示音风格",
        "voice_type": "personal",
        "gender": "U",
        "ageGroup": "adult",
    }
    voices = [
        dict(VOICE_NARRATOR),
        system_voice,
        {
            "voice_id": "char_u_human_neutral",
            "name": "中性·温和",
            "description": "温和自然的中性人声",
            "voice_type": "personal",
            "gender": "U",
            "ageGroup": "adult",
        },
        {
            "voice_id": "char_m_human",
            "name": "青年·清朗",
            "description": "清朗的青年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
    ]

    spans, _cast = asyncio.run(
        ChapterDirector(StudioConfig()).direct_chapter(
            paragraphs=["鬼脸说道：“嘿嘿。”", "红薯说道：“来了。”"],
            available_voices=voices,
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    dialogue = [span for span in spans if span.is_dialogue]
    assert dialogue
    voice_ids = [span.voice_id for span in dialogue]
    assert "char_u_system_ai" not in voice_ids
    assert all(voice_ids)

    coerced = _coerce_voice(system_voice)
    assert coerced is not None
    assert director_module._is_system_ai_voice(coerced) is True
    assert director_module._is_system_ai_character("系统") is True
    assert director_module._is_system_ai_character("鬼脸") is False
    assert director_module._is_system_ai_character("红薯", "普通村民") is False

    picked = ChapterDirector(StudioConfig())._pick_voice(
        [_coerce_voice(voice, index) for index, voice in enumerate(voices)],
        gender="U",
        age_group="adult",
        persona="",
        used_counts={},
        narrator_id="voice_narrator",
    )
    assert picked.voice_id != "char_u_system_ai"


# ---------------------------------------------------------------------------
# T9. Every narrator voice is excluded, including legacy voc_narrator_*
# ---------------------------------------------------------------------------
def test_all_narrator_voices_including_voc_narrator_excluded():
    voices = [
        dict(VOICE_NARRATOR),
        {
            "voice_id": "voc_narrator_male",
            "name": "旧版旁白男声",
            "description": "低沉叙述男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
        {
            "voice_id": "tagged_voice",
            "name": "朗读男声",
            "description": "温和朗读男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
            "tags": ["旁白"],
        },
        {
            "voice_id": "flagged_voice",
            "name": "旧版说书人",
            "description": "平稳男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
            "is_narrator": True,
        },
        dict(VOICE_MALE),
        dict(VOICE_FEMALE),
    ]

    coerced = [
        voice for voice in (_coerce_voice(raw, index) for index, raw in enumerate(voices))
        if voice is not None
    ]
    narrator_ids = {
        voice.voice_id for voice in coerced if director_module._is_narrator_voice(voice)
    }
    assert narrator_ids == {
        "voice_narrator",
        "voc_narrator_male",
        "tagged_voice",
        "flagged_voice",
    }

    roster = ChapterDirector(StudioConfig())._build_casting_roster(
        coerced, narrator_id="voice_narrator"
    )
    assert all(voice_id not in roster for voice_id in narrator_ids)
    assert "voice_male" in roster

    spans, _cast = asyncio.run(
        ChapterDirector(StudioConfig()).direct_chapter(
            paragraphs=["他说道：“一。”", "她说道：“二。”"],
            available_voices=voices,
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )
    dialogue_voice_ids = {
        span.voice_id for span in spans if span.is_dialogue
    }
    assert dialogue_voice_ids
    assert not (dialogue_voice_ids & narrator_ids)


# ---------------------------------------------------------------------------
# T10. Legacy voc_* voices are only reused by already-bound characters
# ---------------------------------------------------------------------------
def test_legacy_voc_voices_not_assigned_to_new_characters():
    voices = [
        dict(VOICE_NARRATOR),
        {
            "voice_id": "char_m_modern",
            "name": "青年·沉稳",
            "description": "沉稳的青年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
        {
            "voice_id": "char_m_modern_2",
            "name": "大叔·厚实",
            "description": "厚实的成年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
        {
            "voice_id": "voc_legacy_male",
            "name": "旧版·冷峻男声",
            "description": "冷峻的旧版男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
    ]

    spans, cast = asyncio.run(
        ChapterDirector(StudioConfig()).direct_chapter(
            paragraphs=[
                "他站在门口，林凡说道：“旧人。”",
                "他抬起头，周寒说道：“新人。”",
            ],
            available_voices=voices,
            book_cast=[
                CastEntry(
                    name="林凡",
                    gender="M",
                    voice_id="voc_legacy_male",
                    voiceName="旧版·冷峻男声",
                    lineCount=5,
                )
            ],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    by_speaker = {
        span.speaker: span.voice_id for span in spans if span.is_dialogue
    }
    assert by_speaker["林凡"] == "voc_legacy_male"
    assert "voc_legacy_male" not in {
        voice_id
        for speaker, voice_id in by_speaker.items()
        if speaker != "林凡"
    }
    new_entries = [
        entry for entry in cast if entry.name not in {"林凡"}
    ]
    assert new_entries
    assert all(
        not entry.voice_id.startswith("voc_") for entry in new_entries
    )

    # With no modern char_* voices the legacy catalogue is still usable.
    legacy_only = [
        dict(VOICE_NARRATOR),
        {
            "voice_id": "voc_only_male",
            "name": "旧版·沉稳男声",
            "description": "沉稳的成年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
    ]
    picked = ChapterDirector(StudioConfig())._pick_voice(
        [
            voice
            for voice in (
                _coerce_voice(raw, index) for index, raw in enumerate(legacy_only)
            )
            if voice is not None
        ],
        gender="M",
        age_group="adult",
        persona="",
        used_counts={},
        narrator_id="voice_narrator",
    )
    assert picked.voice_id == "voc_only_male"


# ---------------------------------------------------------------------------
# Elder fallback: several elders in one chapter must not collide
# ---------------------------------------------------------------------------
def test_elder_roles_fall_back_to_mature_adult_voices_without_collision():
    voices = [
        dict(VOICE_NARRATOR),
        {
            "voice_id": "char_m_elder_sage",
            "name": "长老·苍老沧桑",
            "description": "苍老沙哑的老年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "elder",
        },
        {
            "voice_id": "char_m_adult_uncle",
            "name": "大叔·成熟厚实",
            "description": "沉稳可靠的中年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
        {
            "voice_id": "char_m_adult_gentle",
            "name": "公子·温润儒雅",
            "description": "温润柔和的青年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
        },
    ]

    spans, _cast = asyncio.run(
        ChapterDirector(StudioConfig()).direct_chapter(
            paragraphs=["老者甲说道：“一。”", "老者乙说道：“二。”"],
            available_voices=voices,
            book_cast=[
                CastEntry(name="老者甲", gender="M", ageGroup="elder"),
                CastEntry(name="老者乙", gender="M", ageGroup="elder"),
            ],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    dialogue = [span for span in spans if span.is_dialogue]
    voice_ids = [span.voice_id for span in dialogue]
    assert len(voice_ids) == 2
    assert voice_ids[0] != voice_ids[1]
    assert voice_ids[0] == "char_m_elder_sage"
    assert voice_ids[1].startswith("char_m_adult_")


# ---------------------------------------------------------------------------
# T11. Discarded speaker never overwrites gender; ephemeral minor works
# ---------------------------------------------------------------------------
class _DiscardedAndEphemeralLlmClient:
    """Emit one garbage speaker, one ephemeral minor title, and one real role."""

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        payload = dict(json or {})
        if _is_stage_a_request(payload):
            characters = {
                "characters": [
                    {
                        "name": "苏晴",
                        "gender": "F",
                        "age": "youth",
                        "is_minor": False,
                    },
                    {
                        "name": "黑袍老者",
                        "gender": "M",
                        "age": "elder",
                        "is_minor": True,
                    },
                ]
            }
            return _StubLlmResponse(
                json_module.dumps(characters, ensure_ascii=False)
            )
        quotes = [
            int(value)
            for value in re.findall(r"^\[Q(\d+)\]", _llm_user_text(payload), re.M)
        ]
        items = []
        for order, quote in enumerate(quotes):
            if order == 0:
                # Discarded invalid speaker must NOT overwrite 苏晴's gender="F".
                items.append(
                    {
                        "q": quote,
                        "is_dialogue": True,
                        "speaker": "未知",
                        "gender": "M",
                        "age": "elder",
                        "voice_id": "char_m_elder_sage",
                        "emotion": "",
                    }
                )
            elif order == 1:
                items.append(
                    {
                        "q": quote,
                        "is_dialogue": True,
                        "speaker": "黑袍老者",
                        "gender": "M",
                        "age": "elder",
                        "emotion": "",
                    }
                )
            else:
                items.append(
                    {
                        "q": quote,
                        "is_dialogue": True,
                        "speaker": "苏晴",
                        "gender": "F",
                        "age": "youth",
                        "emotion": "",
                    }
                )
        return _StubLlmResponse(json_module.dumps({"items": items}, ensure_ascii=False))


def test_invalid_speaker_does_not_overwrite_gender_and_ephemeral_minor_works():
    voices = [
        dict(VOICE_NARRATOR),
        {
            "voice_id": "char_f_youth_lively",
            "name": "少女·灵动",
            "description": "清脆灵动的少女声线",
            "voice_type": "personal",
            "gender": "F",
            "ageGroup": "youth",
        },
        {
            "voice_id": "char_m_elder_sage",
            "name": "长老·苍老沧桑",
            "description": "苍老沙哑的老年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "elder",
        },
        {
            "voice_id": "char_m_youth_steady",
            "name": "青年·沉稳男声",
            "description": "沉稳的青年男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "youth",
        },
    ]
    director = ChapterDirector(
        _llm_config(), http_client=_DiscardedAndEphemeralLlmClient()
    )
    paragraphs = [
        "苏晴说道：“第一句。”",
        "那黑袍老者冷哼一声：“滚开。”",
        "苏晴问道：“然后呢？”",
    ]
    spans, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            available_voices=voices,
            book_cast=[CastEntry(name="苏晴", gender="F", ageGroup="youth")],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    dialogue = [span for span in spans if span.is_dialogue]
    assert len(dialogue) == 3
    assert dialogue[0].speaker == "苏晴"
    assert dialogue[0].gender == "F"
    assert dialogue[0].voice_id == "char_f_youth_lively"
    assert dialogue[1].speaker == "黑袍老者"
    assert dialogue[1].voice_id == "char_m_elder_sage"
    assert dialogue[2].speaker == "苏晴"
    assert dialogue[2].voice_id == "char_f_youth_lively"

    cast_names = {entry.name for entry in cast}
    assert "苏晴" in cast_names
    assert "黑袍老者" not in cast_names
    assert "未知" not in cast_names


# ---------------------------------------------------------------------------
# T12. Strict rule name filter + disallow generic placeholders in CastStore
# ---------------------------------------------------------------------------
def test_rule_strict_name_filter_and_no_generic_persisted(tmp_path):
    from app.pipeline.director import sanitize_character_name

    assert sanitize_character_name("萧筱默诧异", strict_rule=True) is None
    assert sanitize_character_name("深吸口气", strict_rule=True) is None
    assert sanitize_character_name("转口", strict_rule=True) is None
    assert sanitize_character_name("他试探", strict_rule=True) is None
    assert sanitize_character_name("又", strict_rule=True) is None
    assert sanitize_character_name("边", strict_rule=True) is None
    assert sanitize_character_name("林凡", strict_rule=True) == "林凡"

    director = ChapterDirector(StudioConfig())
    paragraphs = [
        "萧筱默诧异道：“怎么回事？”",
        "他深吸口气说：“等等。”",
        "“无名台词。”",
    ]
    spans, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )
    dialogue = [span for span in spans if span.is_dialogue]
    assert all(
        span.speaker not in {"萧筱默诧异", "深吸口气", "他深吸口气"}
        for span in dialogue
    )
    assert all(entry.name != "人物对白" for entry in cast)

    store = CastStore(tmp_path / "cast-data")
    book_hash = "d" * 16
    store.update_after_chapter(book_hash, 0, spans)
    store.merge_cast(
        book_hash,
        [
            CastEntry(name="人物对白", gender="U"),
            CastEntry(name="旁白", gender="U"),
            CastEntry(name="未知", gender="U"),
            CastEntry(name="林凡", gender="M", lineCount=2),
        ],
    )
    loaded_names = {entry.name for entry in store.load_cast(book_hash)}
    assert loaded_names == {"林凡"}


# ---------------------------------------------------------------------------
# T13. Worker cast merge preserves progressed flag & single line increment
# ---------------------------------------------------------------------------
def test_worker_cast_merge_preserves_progressed_flag(tmp_path, fast_audio, monkeypatch):
    from app.store import cast_store as cast_store_module

    _config_value, store, _provider, worker = _new_worker(
        tmp_path,
        provider=_FakeProvider(CATALOG_VOICES),
        catalog=CATALOG_VOICES,
    )
    book_hash = BOOK_HASH
    worker.cast_store.save_cast(
        book_hash,
        [
            CastEntry(
                name="林凡",
                gender="M",
                voice_id="voice_male",
                voiceName="青年·沉稳男主",
                lineCount=1,
                lastSeenChapterIndex=0,
            )
        ],
    )

    progressed_flags: list[bool] = []
    original_merge_pair = cast_store_module._merge_pair

    def spy_merge_pair(current, incoming, valid_voice_ids):
        progressed_flags.append(incoming.lineCount > current.lineCount)
        return original_merge_pair(current, incoming, valid_voice_ids)

    monkeypatch.setattr(cast_store_module, "_merge_pair", spy_merge_pair)

    digests = _seed_book(
        store,
        [
            {
                "title": "第2章",
                "paragraphs": [
                    "林凡说道：“第一句。”",
                    "林凡说道：“第二句。”",
                ],
                "cast": [],
            }
        ],
    )
    asyncio.run(worker.process_chapter(book_hash, digests[0]))

    assert progressed_flags and all(progressed_flags)
    persisted = {
        entry.name: entry for entry in worker.cast_store.load_cast(book_hash)
    }
    assert persisted["林凡"].lineCount == 3


# ---------------------------------------------------------------------------
# Rule-layer hardening & clean_dirty_casts script
# ---------------------------------------------------------------------------
def test_object_positioned_speaker_and_single_char_cues_hardened():
    director = ChapterDirector(StudioConfig())
    paragraphs = [
        "他牵着苏晴的手说道：“跟我走。”",
        "苏晴看着他，说道：“别闹。”",
        "他指着老爹的茶杯：“这茶真香。”",
    ]
    spans, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            book_cast=[CastEntry(name="苏晴", gender="F")],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )
    dialogue = [span for span in spans if span.is_dialogue]
    assert dialogue[0].speaker != "苏晴"
    assert dialogue[1].speaker == "苏晴"
    assert dialogue[1].gender == "F"


def test_clean_dirty_casts_dry_run_and_apply(tmp_path):
    from scripts.clean_dirty_casts import clean_casts_directory

    casts_dir = tmp_path / "casts"
    casts_dir.mkdir(parents=True, exist_ok=True)
    cast_file = casts_dir / f"book_{'e' * 16}.json"
    original_entries = [
        {"name": "人物对白", "gender": "U", "voice_id": "char_u_system_ai", "lineCount": 1},
        {"name": "转口", "gender": "U", "voice_id": "", "lineCount": 2},
        {"name": "萧筱默诧异", "gender": "F", "voice_id": "", "lineCount": 1},
        {"name": "林凡", "gender": "M", "voice_id": "voc_youth_female", "voiceName": "女", "lineCount": 6},
        {"name": "红薯", "gender": "U", "voice_id": "char_u_system_ai", "voiceName": "系统", "lineCount": 4},
        {"name": "系统", "gender": "U", "voice_id": "char_u_system_ai", "voiceName": "系统", "lineCount": 3},
    ]
    cast_file.write_text(
        json_module.dumps(original_entries, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    dry_report = clean_casts_directory(casts_dir, apply=False)
    assert cast_file in dry_report
    assert not cast_file.with_name(f"{cast_file.name}.bak").exists()
    assert len(json_module.loads(cast_file.read_text(encoding="utf-8"))) == 6

    apply_report = clean_casts_directory(casts_dir, apply=True)
    assert cast_file in apply_report
    assert cast_file.with_name(f"{cast_file.name}.bak").exists()

    cleaned = {
        item["name"]: item
        for item in json_module.loads(cast_file.read_text(encoding="utf-8"))
    }
    assert set(cleaned) == {"林凡", "红薯", "系统"}
    assert cleaned["林凡"]["voice_id"] == ""
    assert cleaned["红薯"]["voice_id"] == ""
    assert cleaned["系统"]["voice_id"] == "char_u_system_ai"


# ---------------------------------------------------------------------------
# T14. Dynamic gender correction also applies above the two-line threshold
# ---------------------------------------------------------------------------
class _VoteFemaleLlmClient:
    """Stage B votes every quoted line female; Stage A yields no cards."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        payload = dict(json or {})
        self.requests.append(payload)
        quotes = [
            int(value)
            for value in re.findall(r"^\[Q(\d+)\]", _llm_user_text(payload), re.M)
        ]
        items = [{"q": quote, "gender": "F"} for quote in quotes]
        return _StubLlmResponse(json_module.dumps(items, ensure_ascii=False))


class _StrongStageAFemaleClient:
    """Stage A reports high-confidence female evidence for 林凡."""

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        payload = dict(json or {})
        if _is_stage_a_request(payload):
            characters = {
                "characters": [
                    {
                        "name": "林凡",
                        "aliases": [],
                        "gender": "F",
                        "gender_confidence": "high",
                        "gender_evidence": "她/女子/姑娘",
                        "age": "adult",
                        "persona": "",
                        "persona_tags": [],
                        "is_minor": False,
                        "voice_id": "",
                    }
                ]
            }
            return _StubLlmResponse(
                json_module.dumps(characters, ensure_ascii=False)
            )
        quotes = [
            int(value)
            for value in re.findall(r"^\[Q(\d+)\]", _llm_user_text(payload), re.M)
        ]
        items = [
            {
                "q": quote,
                "is_dialogue": True,
                "speaker": "林凡",
                "gender": "F",
                "age": "adult",
                "emotion": "",
            }
            for quote in quotes
        ]
        return _StubLlmResponse(json_module.dumps({"items": items}, ensure_ascii=False))


def test_gender_correction_works_above_two_lines(tmp_path):
    voices = [dict(voice) for voice in CATALOG_VOICES]

    # Scenario 1: cumulative weighted votes flip an established five-line role.
    director = ChapterDirector(_llm_config(), http_client=_VoteFemaleLlmClient())
    original = CastEntry(
        name="林凡",
        gender="M",
        voice_id="voice_male",
        voiceName="青年·沉稳男主",
        lineCount=5,
        lastSeenChapterIndex=0,
        genderVotes={"M": 2, "F": 0},
    )
    spans, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=[
                "她站在门口，林凡说道：“我回来了。”",
                "她抬起头，林凡说道：“别担心。”",
            ],
            available_voices=voices,
            book_cast=[original],
            chapter_index=1,
            narrator_voice_id="voice_narrator",
        )
    )

    assert director.last_director_mode == "llm"
    flipped = next(entry for entry in cast if entry.name == "林凡")
    assert flipped.gender == "F"
    assert flipped.voice_id == "voice_female"
    assert flipped.voiceName == "御姐·清冷高傲"
    assert flipped.castStabilized is False
    assert flipped.genderVotes["M"] == 2
    assert flipped.genderVotes["F"] >= flipped.genderVotes["M"] + 2
    assert flipped.lineCount == 7
    dialogue = [span for span in spans if span.is_dialogue]
    assert dialogue
    assert all(span.voice_id == "voice_female" for span in dialogue)

    book_hash = "f" * 16
    store = CastStore(tmp_path / "cast-data")
    store.save_cast(book_hash, [original])
    merged = store.merge_cast(
        book_hash,
        cast,
        valid_voice_ids={
            "voice_narrator",
            "voice_male",
            "voice_female",
        },
    )
    persisted = next(entry for entry in merged if entry.name == "林凡")
    assert persisted.gender == "F"
    assert persisted.voice_id == "voice_female"
    assert persisted.voiceName == "御姐·清冷高傲"
    # merge_cast keeps the maximum vote per side instead of re-adding them.
    assert persisted.genderVotes == flipped.genderVotes

    # Scenario 2: one high-confidence Stage A chapter flips a six-line role.
    director = ChapterDirector(
        _llm_config(), http_client=_StrongStageAFemaleClient()
    )
    established = CastEntry(
        name="林凡",
        gender="M",
        voice_id="voice_male",
        voiceName="青年·沉稳男主",
        lineCount=6,
        lastSeenChapterIndex=0,
        genderVotes={"M": 3, "F": 0},
    )
    _spans, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=["林凡说道：“你来了。”", "林凡说道：“坐吧。”"],
            available_voices=voices,
            book_cast=[established],
            chapter_index=1,
            narrator_voice_id="voice_narrator",
        )
    )
    strong = next(entry for entry in cast if entry.name == "林凡")
    assert strong.gender == "F"
    assert strong.voice_id == "voice_female"
    assert strong.genderConfidence == "high"
    assert strong.genderVotes["F"] >= strong.genderVotes["M"] + 2

    # Scenario 3: a user lock is never flipped, even with strong Stage A + Stage B evidence.
    director = ChapterDirector(
        _llm_config(), http_client=_StrongStageAFemaleClient()
    )
    locked = CastEntry(
        name="林凡",
        gender="M",
        voice_id="voice_male",
        voiceName="青年·沉稳男主",
        lockedByUser=True,
        lineCount=6,
        lastSeenChapterIndex=0,
        genderVotes={"M": 0, "F": 0},
    )
    _spans, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=[
                "林凡说道：“你来了。”",
                "林凡说道：“坐吧。”",
                "林凡说道：“走吧。”",
            ],
            available_voices=voices,
            book_cast=[locked],
            chapter_index=1,
            narrator_voice_id="voice_narrator",
        )
    )
    protected = next(entry for entry in cast if entry.name == "林凡")
    assert protected.lockedByUser is True
    assert protected.gender == "M"
    assert protected.voice_id == "voice_male"
    # The opposing votes were still recorded, they just cannot override a lock.
    assert protected.genderVotes["F"] >= protected.genderVotes["M"] + 2


# ---------------------------------------------------------------------------
# T15. Tags pipeline, roster description budget and 12-group persona matching
# ---------------------------------------------------------------------------
def test_tags_pipeline_and_persona_match_rough_sly_charm_capable(tmp_path):
    from app.schemas import VoiceBakeRequest

    request_model = VoiceBakeRequest(
        voice_id="char_tags",
        name="烘焙·粗犷男声",
        description="沙哑粗犷的成年男声",
        sample_text="这是样音。",
        tags=["粗犷", "豪迈"],
        is_narrator=True,
    )
    assert request_model.tags == ["粗犷", "豪迈"]
    assert request_model.is_narrator is True

    provider = _FakeProvider(CATALOG_VOICES)
    provider.register_voice_result = {"voice_id": "upstream_tagged_9"}
    config = _config(tmp_path)
    _write_catalog(config, CATALOG_VOICES)
    app = create_app(config=config, provider=provider, start_worker=False)

    with TestClient(app) as client:
        response = client.post(
            "/api/studio/voices/bake",
            json={
                "voice_id": "char_tags",
                "name": "烘焙·粗犷男声",
                "description": "沙哑粗犷的成年男声",
                "sample_text": "这是样音。",
                "gender": "M",
                "age": "adult",
                "cfg_scale": 3.5,
                "seed": 42,
                "save": True,
                "tags": ["粗犷", "豪迈"],
                "is_narrator": True,
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["saved"] is True
    catalog = json_module.loads(
        (config.resolved_voices_dir() / "catalog_meta.json").read_text(
            encoding="utf-8"
        )
    )
    saved = {entry["voice_id"]: entry for entry in catalog["voices"]}
    baked = saved[body["voice_id"]]
    assert baked["tags"] == ["粗犷", "豪迈"]
    assert baked["is_narrator"] is True

    voice_store = VoiceStore(
        config.resolved_voices_dir(), config.resolved_seed_wavs_dir()
    )
    profiles = voice_store.merge_with_server_voices([])
    profile = next(item for item in profiles if item.voice_id == body["voice_id"])
    assert profile.tags == ["粗犷", "豪迈"]
    assert profile.is_narrator is True

    # _classify_voice_text recognizes 青年 as youth.
    _gender, age, _narrator = _classify_voice_text(
        "青年·清朗男声", "清亮自然的青年声线"
    )
    assert age == "youth"

    # The casting roster keeps descriptions up to 100 chars and appends tags.
    long_desc = "沉稳厚实的成年男声，" + "语调自然清晰，" * 6
    assert 48 < len(long_desc) <= 100
    roster_voice = _coerce_voice(
        {
            "voice_id": "v_long_desc",
            "name": "长描述男声",
            "description": long_desc,
            "gender": "M",
            "voice_type": "personal",
            "ageGroup": "adult",
            "tags": ["粗犷", "豪迈"],
        }
    )
    assert roster_voice is not None
    roster = ChapterDirector(StudioConfig())._build_casting_roster(
        [roster_voice], narrator_id="voice_narrator", limit_per_gender=None
    )
    assert long_desc in roster
    assert "[标签: 粗犷、豪迈]" in roster

    # 12 persona groups, including the six added by Batch 4.
    assert len(director_module._PERSONA_TRAITS) == 12

    raw_voices: list[dict[str, Any]] = [
        dict(VOICE_NARRATOR),
        {
            "voice_id": "v_cold",
            "name": "清冷·御姐",
            "description": "清冷疏离的成年女声",
            "gender": "F",
            "voice_type": "personal",
            "ageGroup": "adult",
        },
        {
            "voice_id": "v_gentle",
            "name": "温柔·邻家",
            "description": "温柔亲切的成年女声",
            "gender": "F",
            "voice_type": "personal",
            "ageGroup": "adult",
        },
        {
            "voice_id": "v_rough",
            "name": "粗犷·豪迈大汉",
            "description": "沙哑粗犷的成年男声",
            "gender": "M",
            "voice_type": "personal",
            "ageGroup": "adult",
            "tags": ["粗犷", "豪迈"],
        },
        {
            "voice_id": "v_sly",
            "name": "阴柔·谋士",
            "description": "阴沉诡谲的成年男声",
            "gender": "M",
            "voice_type": "personal",
            "ageGroup": "adult",
        },
        {
            "voice_id": "v_charm",
            "name": "妩媚·妖娆",
            "description": "慵懒妩媚的成年女声",
            "gender": "F",
            "voice_type": "personal",
            "ageGroup": "adult",
        },
        {
            "voice_id": "v_capable",
            "name": "干练·女强",
            "description": "利落果断的成年女声",
            "gender": "F",
            "voice_type": "personal",
            "ageGroup": "adult",
        },
        {
            "voice_id": "v_scholar",
            "name": "儒雅·书生",
            "description": "温润清润的成年男声",
            "gender": "M",
            "voice_type": "personal",
            "ageGroup": "adult",
        },
        {
            "voice_id": "v_arrogant",
            "name": "桀骜·轻狂",
            "description": "傲慢张扬的成年男声",
            "gender": "M",
            "voice_type": "personal",
            "ageGroup": "adult",
        },
    ]
    persona_voices = [
        voice
        for voice in (
            _coerce_voice(raw, index) for index, raw in enumerate(raw_voices)
        )
        if voice is not None
    ]
    director = ChapterDirector(StudioConfig())

    expected = {
        "粗犷豪迈": ("M", ["粗犷"], "v_rough"),
        "阴柔诡谲": ("M", ["阴柔"], "v_sly"),
        "妩媚妖娆": ("F", ["妩媚"], "v_charm"),
        "干练女强": ("F", ["干练"], "v_capable"),
        "儒雅书生": ("M", ["儒雅"], "v_scholar"),
        "桀骜轻狂": ("M", ["桀骜"], "v_arrogant"),
    }
    for persona, (gender, tags, expected_id) in expected.items():
        picked = director._pick_voice(
            persona_voices,
            gender=gender,
            age_group="adult",
            persona=persona,
            used_counts={},
            narrator_id="voice_narrator",
            persona_tags=tags,
        )
        assert picked.voice_id == expected_id, persona

    # Direct persona-tag ∩ voice-tag intersection: +14 per tag, capped at +42,
    # measured on neutral voices whose text matches no persona group.
    character_tags = ["标签甲", "标签乙", "标签丙", "标签丁"]
    tagged = _coerce_voice(
        {
            "voice_id": "v_tagged",
            "name": "音色A",
            "description": "成年男声",
            "gender": "M",
            "tags": character_tags,
        }
    )
    untagged = _coerce_voice(
        {
            "voice_id": "v_untagged",
            "name": "音色A",
            "description": "成年男声",
            "gender": "M",
        }
    )
    assert tagged is not None and untagged is not None
    base_score = director._voice_profile_score(
        untagged, age_group="adult", persona="", persona_tags=character_tags
    )
    capped_score = director._voice_profile_score(
        tagged, age_group="adult", persona="", persona_tags=character_tags
    )
    assert capped_score - base_score == 42

    one_tag_voice = _coerce_voice(
        {
            "voice_id": "v_one_tag",
            "name": "音色A",
            "description": "成年男声",
            "gender": "M",
            "tags": ["标签甲"],
        }
    )
    assert one_tag_voice is not None
    one_tag_score = director._voice_profile_score(
        one_tag_voice,
        age_group="adult",
        persona="",
        persona_tags=character_tags,
    )
    assert one_tag_score - base_score == 14


# ---------------------------------------------------------------------------
# T16. Early persona recast only fires for an empty, unproven persona
# ---------------------------------------------------------------------------
class _PersonaStageALlmClient:
    """Stage A supplies persona tags (and optionally a competing voice)."""

    def __init__(
        self,
        tags: list[str],
        *,
        voice_id: str = "",
        persona: str = "",
        gender: str = "M",
    ) -> None:
        self.tags = tags
        self.voice_id = voice_id
        self.persona = persona
        self.gender = gender

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        payload = dict(json or {})
        if _is_stage_a_request(payload):
            characters = {
                "characters": [
                    {
                        "name": "林凡",
                        "aliases": [],
                        "gender": self.gender,
                        "gender_confidence": "high",
                        "gender_evidence": "他/男子",
                        "age": "adult",
                        "persona": self.persona,
                        "persona_tags": self.tags,
                        "is_minor": False,
                        "voice_id": self.voice_id,
                    }
                ]
            }
            return _StubLlmResponse(
                json_module.dumps(characters, ensure_ascii=False)
            )
        quotes = [
            int(value)
            for value in re.findall(r"^\[Q(\d+)\]", _llm_user_text(payload), re.M)
        ]
        items = [
            {
                "q": quote,
                "is_dialogue": True,
                "speaker": "林凡",
                "gender": self.gender,
                "age": "adult",
                "emotion": "",
            }
            for quote in quotes
        ]
        return _StubLlmResponse(json_module.dumps({"items": items}, ensure_ascii=False))


def test_early_recast_only_when_empty_persona_and_low_lines():
    recast_voices = [
        dict(VOICE_NARRATOR),
        {
            "voice_id": "voice_plain",
            "name": "普通男声",
            "description": "普通的成年男声",
            "gender": "M",
            "voice_type": "personal",
            "ageGroup": "adult",
        },
        {
            "voice_id": "voice_rough",
            "name": "粗犷·豪迈大汉",
            "description": "沙哑粗犷的成年男声",
            "gender": "M",
            "voice_type": "personal",
            "ageGroup": "adult",
            "tags": ["粗犷", "豪迈"],
        },
        {
            "voice_id": "voice_steady",
            "name": "沉稳大叔",
            "description": "沉稳的成年男声",
            "gender": "M",
            "voice_type": "personal",
            "ageGroup": "adult",
        },
    ]
    paragraphs = ["林凡说道：“第一句。”", "林凡说道：“第二句。”"]

    def run_chapter(
        tags: list[str],
        *,
        line_count: int,
        persona: str = "",
        stabilized: bool = False,
        stage_voice_id: str = "",
    ) -> CastEntry:
        client = _PersonaStageALlmClient(tags, voice_id=stage_voice_id)
        director = ChapterDirector(_llm_config(), http_client=client)
        _spans, cast = asyncio.run(
            director.direct_chapter(
                paragraphs=paragraphs,
                available_voices=recast_voices,
                book_cast=[
                    CastEntry(
                        name="林凡",
                        gender="M",
                        voice_id="voice_plain",
                        voiceName="普通男声",
                        persona=persona,
                        castStabilized=stabilized,
                        lineCount=line_count,
                        lastSeenChapterIndex=0,
                    )
                ],
                chapter_index=1,
                narrator_voice_id="voice_narrator",
            )
        )
        return next(entry for entry in cast if entry.name == "林凡")

    # Scenario 1: every precondition holds -> one silent recast and stabilized.
    recast = run_chapter(["粗犷"], line_count=2)
    assert recast.voice_id == "voice_rough"
    assert recast.voiceName == "粗犷·豪迈大汉"
    assert recast.castStabilized is True
    assert recast.personaTags == ["粗犷"]

    # Scenario 2: three lines already -> no recast even with a Stage A voice.
    established = run_chapter(
        ["粗犷"], line_count=3, stage_voice_id="voice_rough"
    )
    assert established.voice_id == "voice_plain"
    assert established.castStabilized is False

    # Scenario 3: an existing persona -> no recast.
    with_persona = run_chapter(["粗犷"], line_count=1, persona="温和")
    assert with_persona.voice_id == "voice_plain"
    assert with_persona.persona == "温和"

    # Scenario 4: already stabilized -> no recast.
    stabilized = run_chapter(["粗犷"], line_count=1, stabilized=True)
    assert stabilized.voice_id == "voice_plain"
    assert stabilized.castStabilized is True

    # Scenario 5: the best candidate is < 25 points better -> no recast.
    near_miss = run_chapter(["沉稳"], line_count=1)
    assert near_miss.voice_id == "voice_plain"
    assert near_miss.castStabilized is False


# ---------------------------------------------------------------------------
# T18. Deterministic per-span seeds + CPU-only selective ASR
# ---------------------------------------------------------------------------
def test_deterministic_seed_and_cpu_selective_asr(
    tmp_path, monkeypatch, fast_audio
):
    # -- 1. dynamic deterministic seed, stable across segments/chapters ----
    paragraphs = ["他说道：“第一句。”", "她说道：“第二句。”", "他说道：“第三句。”"]
    for index in range(6):
        repeated_seeds = {
            compute_segment_seed("book_a", 2, index) for _ in range(3)
        }
        assert len(repeated_seeds) == 1

    director = ChapterDirector(StudioConfig())
    spans, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            book_hash="book_a",
            chapter_index=2,
        )
    )
    expected = [
        compute_segment_seed("book_a", 2, index) for index in range(len(spans))
    ]
    assert [span.seed for span in spans] == expected
    repeated, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            book_hash="book_a",
            chapter_index=2,
        )
    )
    assert [span.seed for span in repeated] == expected

    for span in spans:
        assert 1 <= span.seed <= 2_000_000_000
        assert span.seed != 42
    assert len({span.seed for span in spans}) == len(spans)

    # Different chapter_index / book_hash must yield different seeds.
    assert compute_segment_seed("book_a", 3, 0) != expected[0]
    assert compute_segment_seed("book_b", 2, 0) != expected[0]
    other_chapter, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            book_hash="book_a",
            chapter_index=3,
        )
    )
    assert other_chapter[0].seed == compute_segment_seed("book_a", 3, 0)
    other_book, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            book_hash="book_b",
            chapter_index=2,
        )
    )
    assert other_book[0].seed == compute_segment_seed("book_b", 2, 0)

    # -- 2. red line A: plain dialogue never raises CFG --------------------
    assert (
        select_cfg_scale("", requested_cfg=2.5, text="这是一句平淡的对白。")
        == 1.0
    )
    assert (
        select_cfg_scale("", requested_cfg=None, text="她点头道好。") == 1.0
    )

    # -- 3. safe defaults + legacy boolean mapping (red line B) ------------
    default_config = StudioConfig()
    assert default_config.asr_check_mode == "off"
    assert default_config.asr_check_device == "cpu"
    assert default_config.asr_check_compute_type == "int8"
    assert default_config.resolved_asr_check_mode() == "off"

    legacy = StudioConfig.from_mapping({"asr_check": {"enabled": True}})
    assert legacy.asr_check_mode == "all"
    assert legacy.resolved_asr_check_mode() == "all"

    explicit = StudioConfig.from_mapping(
        {
            "asr_check": {
                "mode": "selective",
                "device": "cpu",
                "compute_type": "int8",
            }
        }
    )
    assert explicit.asr_check_mode == "selective"
    assert explicit.asr_check_device == "cpu"
    assert explicit.asr_check_compute_type == "int8"

    whisper_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _StubWhisperModel:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            whisper_calls.append((args, kwargs))

    stub_module = type(sys)("faster_whisper")
    stub_module.WhisperModel = _StubWhisperModel
    monkeypatch.setitem(sys.modules, "faster_whisper", stub_module)
    # A fresh cache keeps the stub out of the module-level model cache.
    monkeypatch.setattr(quality_gate_module, "_WHISPER_MODELS", {})

    model = quality_gate_module._load_whisper_model("tiny")
    assert isinstance(model, _StubWhisperModel)
    assert whisper_calls == [
        (
            ("tiny",),
            {"device": "cpu", "compute_type": "int8", "cpu_threads": 4},
        )
    ]
    assert quality_gate_module._load_whisper_model("tiny") is model
    assert len(whisper_calls) == 1

    # -- 4. selective ASR trigger rules ------------------------------------
    plain_line = "他慢慢走进房间轻轻坐在那把旧椅子"  # 16 chars, cps 4.0
    assert should_run_asr_check("selective", plain_line, 4000) is False
    assert should_run_asr_check("off", plain_line, 4000) is False
    assert should_run_asr_check("all", plain_line, 4000) is True
    assert (
        should_run_asr_check(
            "all", plain_line, 4000, quality_flag="warn_speed"
        )
        is False
    )
    assert should_run_asr_check(
        "selective", plain_line, 4000, quality_flag="warn_asr"
    ) is False

    # Condition 1: more than 60 effective characters.
    assert should_run_asr_check("selective", "字" * 61, 15250) is True

    # Condition 2: speech rate near an acceptance edge.
    assert should_run_asr_check("selective", "他慢慢走进房间坐下来", 4500) is True
    high_cps = "他慢慢走进房间轻轻坐在那把旧椅子上看看窗"  # 20 chars, cps ~6.9
    assert should_run_asr_check("selective", high_cps, 2900) is True

    # Condition 3: consecutive digits / Latin words / dense punctuation.
    assert should_run_asr_check("selective", "编号1024已收到", 2000) is True
    assert should_run_asr_check("selective", "他说VIP会员已到期", 2000) is True
    dense_punctuation = "喂，你、我、他，都别动，快看！"
    assert sum(
        1
        for char in dense_punctuation
        if char in "，。！？、；：,.!?;:"
    ) >= 6
    assert should_run_asr_check("selective", dense_punctuation, 3000) is True
    # The "[笑]" brackets are stripped, so they never count as punctuation:
    # four real marks plus two brackets must stay below the dense threshold.
    assert should_run_asr_check("selective", "[笑]喂，你，我，他。", 2000) is False

    # -- end-to-end: only the suspicious dialogue is transcribed ----------
    transcription_calls: list[bytes] = []

    def transcriber(audio: bytes) -> str:
        transcription_calls.append(audio)
        return "完全错误的转录内容"

    _config_value, store, _provider, worker = _new_worker(
        tmp_path,
        asr_check_mode="selective",
        asr_check_device="cpu",
        asr_check_compute_type="int8",
    )
    worker._asr_transcriber = transcriber
    worker.asr_transcriber = transcriber

    book_hash = BOOK_HASH
    digests = _seed_book(
        store,
        [
            {
                "title": "第一章 选择性抽检",
                "paragraphs": [
                    plain_line,
                    "林凡说道：“编号1024已收到，请立刻核对身份信息。”",
                ],
            }
        ],
    )
    digest = digests[0]
    asyncio.run(worker.process_chapter(book_hash, digest))

    # Exactly one segment (the digits dialogue) reached the transcriber; the
    # ordinary short sentence skipped ASR entirely.
    assert len(transcription_calls) == 1
    manifest = store.load_manifest(book_hash, digest)
    assert manifest is not None
    segments = manifest["segments"]
    plain_segment = next(
        segment for segment in segments if plain_line in segment["ttsText"]
    )
    suspicious_segment = next(
        segment for segment in segments if "编号1024" in segment["ttsText"]
    )
    assert plain_segment["qualityFlag"] == "ok"
    assert suspicious_segment["qualityFlag"] == "warn_asr"
    assert "expected=编号1024已收到" in suspicious_segment["qualityNote"]
