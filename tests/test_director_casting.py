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
from app.pipeline.audio_post import SAMPLE_RATE
from app.pipeline.director import (
    ChapterDirector,
    _classify_voice_text,
    _coerce_voice,
    _gender_compatible,
    _parse_attributions_json,
)
from app.pipeline.splitter import compute_content_digest, extract_intact_spans
from app.pipeline.worker import StudioWorker
from app.providers.base import TtsProvider
from app.providers.breeze_cpp import RealtimePriorityGate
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

    def fake_postprocess(pcm, sample_rate=SAMPLE_RATE, bitrate="40k", ffmpeg_bin=""):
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
    assert sum(1 for line in lines if "| 男 |" in line) == 10
    assert sum(1 for line in lines if "| 女 |" in line) == 10
    assert len(lines) == 20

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
        self.posts.append(dict(json or {}))
        return _ScriptResponse({"voice_id": "unexpected", "saved": True})


def test_bake_default_voices_script_presets_and_dedup(monkeypatch, capsys):
    module = _load_bake_script()
    presets = module.DEFAULT_VOICES

    assert len(presets) == 18
    assert len({preset.voice_id for preset in presets}) == 18
    assert len({preset.name for preset in presets}) == 18

    last_preset = presets[-1]
    assert last_preset.voice_id == "char_u_system_ai"
    gender, _age, _narrator = _classify_voice_text(
        last_preset.name, last_preset.description
    )
    assert gender == "U"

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
    assert "成功 0 个，跳过 18 个" in output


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
