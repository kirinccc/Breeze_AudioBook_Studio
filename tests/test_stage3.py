"""Stage 3 tests: cast store, director, ASR gate, worker and studio routes.

Everything is hermetic: a fake :class:`TtsProvider` supplies deterministic PCM,
FFmpeg is stubbed inside worker tests, and the optional LLM is replaced with a
recording stub.  No network access or running ``breeze-server`` is required.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re

import pytest
from fastapi.testclient import TestClient

from app.config import StudioConfig
from app.main import create_app
from app.pipeline import quality_gate as quality_gate_module
from app.pipeline.audio_post import SAMPLE_RATE
from app.pipeline.director import NARRATOR, ChapterDirector
from app.pipeline.quality_gate import (
    compute_cer,
    evaluate_asr_quality,
    normalize_asr_text,
)
from app.pipeline.splitter import compute_content_digest, extract_intact_spans
from app.pipeline.worker import StudioWorker
from app.providers.base import TtsProvider
from app.providers.breeze_cpp import RealtimePriorityGate
from app.schemas import CastEntry
from app.store.cast_store import CastStore
from app.store.pack_store import PackStore
from app.store.voice_store import VoiceStore


BOOK_URL = "https://example.com/books/stage3"
BOOK_HASH = hashlib.md5(BOOK_URL.encode("utf-8")).hexdigest()

CATALOG_VOICES = [
    {
        "voice_id": "voice_narrator",
        "name": "旁白·沉稳男声",
        "description": "沉稳的旁白男声",
        "voice_type": "personal",
        "gender": "M",
        "ageGroup": "adult",
    },
    {
        "voice_id": "voice_lin",
        "name": "清朗少年",
        "description": "清亮活泼的少年男声",
        "voice_type": "personal",
        "gender": "M",
        "ageGroup": "youth",
    },
    {
        "voice_id": "voice_su",
        "name": "温柔女声",
        "description": "温柔清澈的女声",
        "voice_type": "personal",
        "gender": "F",
        "ageGroup": "adult",
    },
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _fake_pcm(duration_ms: float = 3000.0, seed: int = 0) -> bytes:
    """Return deterministic s16le PCM whose amplitude depends on ``seed``."""
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    value = 1800 + (int(seed) % 11) * 97
    return value.to_bytes(2, "little", signed=True) * frames


class FakeTtsProvider(TtsProvider):
    """Deterministic provider with seed-dependent PCM bytes."""

    provider_name = "fake"

    def __init__(self, default_ms: float = 3000.0) -> None:
        self.calls: list[dict] = []
        self.design_calls: list[dict] = []
        self.registered: list[dict] = []
        self.default_ms = default_ms

    async def health(self) -> dict:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict]:
        return [dict(voice) for voice in CATALOG_VOICES]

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
                "split_chars": split_chars,
            }
        )
        return _fake_pcm(self.default_ms, int(seed or 42))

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
    ) -> dict:
        self.registered.append(
            {
                "name": name,
                "ref_audio_wav": ref_audio_wav,
                "ref_text": ref_text,
                "description": description,
                "metadata": dict(metadata or {}),
            }
        )
        return {"voice_id": f"upstream_{len(self.registered)}", "name": name}


@pytest.fixture()
def fast_audio(monkeypatch):
    """Replace FFmpeg with deterministic in-memory containers."""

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
    monkeypatch.setattr(
        "app.pipeline.worker.decode_audio_to_pcm", fake_decode
    )


def _config(tmp_path, **overrides) -> StudioConfig:
    token = overrides.pop("token", None)
    values = {
        "data_dir": str(tmp_path / "data"),
        "voices_dir": str(tmp_path / "voices"),
        "seed_wavs_dir": str(tmp_path / "seed_wavs"),
        "chapter_title_announce": False,
        "max_quality_retries": 0,
    }
    if token is not None:
        values["studio_token"] = token
    values.update(overrides)
    return StudioConfig(**values)


def _write_catalog(config: StudioConfig, voices=None) -> None:
    voices_dir = config.resolved_voices_dir()
    voices_dir.mkdir(parents=True, exist_ok=True)
    payload = {"voices": [dict(voice) for voice in (voices or CATALOG_VOICES)]}
    (voices_dir / "catalog_meta.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _new_worker(
    tmp_path,
    *,
    asr_transcriber=None,
    with_catalog: bool = True,
    **overrides,
):
    config = _config(tmp_path, **overrides)
    if with_catalog:
        _write_catalog(config)
    store = PackStore(config.resolved_data_dir())
    provider = FakeTtsProvider()
    voice_store = VoiceStore(
        config.resolved_voices_dir(), config.resolved_seed_wavs_dir()
    )
    worker = StudioWorker(
        store,
        provider,
        voice_store,
        RealtimePriorityGate(cooldown_sec=0.0),
        config,
        cast_store=CastStore(store.data_dir),
        asr_transcriber=asr_transcriber,
    )
    return config, store, provider, worker


def _make_app(tmp_path, *, catalog: bool = True, **overrides):
    config = _config(tmp_path, **overrides)
    if catalog:
        _write_catalog(config)
    app = create_app(
        config=config,
        provider=FakeTtsProvider(),
        start_worker=False,
    )
    return app, config


def _seed_book(store: PackStore, chapters: list[dict], job_id: str = "job_stage3"):
    """Persist sources and queue rows for a small deterministic book."""
    entries: list[dict] = []
    seeded: list[tuple[str, bool]] = []
    book_title = chapters[0].get("bookTitle", "测试书") if chapters else "测试书"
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
                "pronunciationMap": chapter.get("pronunciationMap") or {},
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
        seeded.append((digest, includes_title))
    store.upsert_job_and_chapters(
        job_id, BOOK_HASH, BOOK_URL, entries, book_title
    )
    return BOOK_HASH, seeded


# ---------------------------------------------------------------------------
# CastStore
# ---------------------------------------------------------------------------
def test_merge_cast_keeps_valid_lock_and_downgrades_stale_cloud_voice(tmp_path):
    store = CastStore(tmp_path / "cast-data")
    book_hash = "a" * 16
    store.save_cast(
        book_hash,
        [
            CastEntry(
                name="林凡",
                gender="M",
                voice_id="voice_lin",
                voiceName="清朗少年",
                lockedByUser=True,
                lineCount=2,
                lastSeenChapterIndex=1,
            )
        ],
    )

    merged = store.merge_cast(
        book_hash,
        [
            CastEntry(
                name="苏婉",
                gender="F",
                voice_id="voice_su",
                voiceName="温柔女声",
                lockedByUser=True,
                lineCount=1,
            ),
            CastEntry(
                name="旧角色",
                gender="U",
                voice_id="ghost_cloud_voice",
                voiceName="云端旧音色",
                lockedByUser=True,
            ),
        ],
        valid_voice_ids={"voice_lin", "voice_su"},
    )
    entries = {entry.name: entry for entry in merged}
    assert entries["林凡"].lockedByUser is True
    assert entries["林凡"].voice_id == "voice_lin"
    assert entries["苏婉"].lockedByUser is True
    assert entries["苏婉"].voice_id == "voice_su"
    assert entries["旧角色"].lockedByUser is False
    assert entries["旧角色"].voice_id == ""
    assert entries["旧角色"].voiceName == ""

    persisted = {entry.name: entry for entry in store.load_cast(book_hash)}
    assert persisted["林凡"].lockedByUser is True
    assert persisted["旧角色"].lockedByUser is False
    assert persisted["旧角色"].voice_id == ""

    # An unlocked incoming update must never overwrite an existing valid lock.
    merged = store.merge_cast(
        book_hash,
        [
            CastEntry(
                name="林凡",
                gender="M",
                voice_id="voice_su",
                voiceName="温柔女声",
                lockedByUser=False,
                lineCount=5,
            )
        ],
        valid_voice_ids={"voice_lin", "voice_su"},
    )
    entry = next(item for item in merged if item.name == "林凡")
    assert entry.lockedByUser is True
    assert entry.voice_id == "voice_lin"
    assert entry.lineCount == 5


def test_select_active_cast_filters_recent_lock_and_mention(tmp_path):
    store = CastStore(tmp_path / "cast-data")
    entries = [
        CastEntry(name="锁定角色", lockedByUser=True, lastSeenChapterIndex=0),
        CastEntry(name="近期角色", lastSeenChapterIndex=6),
        CastEntry(name="久远角色", lastSeenChapterIndex=4),
        CastEntry(name="提及角色", lastSeenChapterIndex=0, aliases=["小提"]),
        CastEntry(name="未提及角色", lastSeenChapterIndex=-1),
    ]

    active = store.select_active_cast(
        entries,
        chapter_index=10,
        body_text="他看见了提及角色，又唤了一声小提。",
    )
    assert [entry.name for entry in active] == ["锁定角色", "近期角色", "提及角色"]

    # Exactly five chapters ago still counts as "recent".
    assert [
        entry.name
        for entry in store.select_active_cast(
            [CastEntry(name="边界角色", lastSeenChapterIndex=5)],
            chapter_index=10,
        )
    ] == ["边界角色"]
    assert (
        store.select_active_cast(
            [CastEntry(name="太久角色", lastSeenChapterIndex=0)],
            chapter_index=10,
        )
        == []
    )


def test_merge_alias_folds_entry_and_counts(tmp_path):
    store = CastStore(tmp_path / "cast-data")
    book_hash = "b" * 16
    store.save_cast(
        book_hash,
        [
            CastEntry(
                name="林凡",
                gender="M",
                lineCount=3,
                lastSeenChapterIndex=2,
                aliases=["林兄"],
            ),
            CastEntry(
                name="林小凡",
                gender="M",
                lineCount=4,
                lastSeenChapterIndex=5,
                aliases=["小凡"],
            ),
        ],
    )

    merged = store.merge_alias(book_hash, "林凡", "林小凡")
    assert [entry.name for entry in merged] == ["林凡"]
    primary = merged[0]
    assert set(primary.aliases) == {"林兄", "林小凡", "小凡"}
    assert primary.lineCount == 7
    assert primary.lastSeenChapterIndex == 5

    persisted = store.load_cast(book_hash)
    assert [entry.name for entry in persisted] == ["林凡"]
    assert set(persisted[0].aliases) == {"林兄", "林小凡", "小凡"}
    assert persisted[0].lineCount == 7


def test_update_after_chapter_preserves_valid_locked_voice(tmp_path):
    store = CastStore(tmp_path / "cast-data")
    book_hash = "c" * 16
    store.save_cast(
        book_hash,
        [
            CastEntry(
                name="林凡",
                gender="M",
                voice_id="voice_lin",
                voiceName="清朗少年",
                lockedByUser=True,
                lineCount=0,
                lastSeenChapterIndex=-1,
            )
        ],
    )

    updated = store.update_after_chapter(
        book_hash,
        3,
        [
            {"speaker": "林凡", "is_dialogue": True},
            {"speaker": "林凡", "is_dialogue": True},
            {"speaker": "旁白", "is_dialogue": False},
        ],
        valid_voice_ids={"voice_lin", "voice_su"},
    )
    entry = next(item for item in updated if item.name == "林凡")
    assert entry.lockedByUser is True
    assert entry.voice_id == "voice_lin"
    assert entry.voiceName == "清朗少年"
    assert entry.lineCount == 2
    assert entry.lastSeenChapterIndex == 3


# ---------------------------------------------------------------------------
# ChapterDirector
# ---------------------------------------------------------------------------
def test_chapter_director_keeps_character_voice_stable_across_chapters():
    director = ChapterDirector(StudioConfig())
    cast = [CastEntry(name="林凡", gender="M", ageGroup="youth")]
    voices = [dict(voice) for voice in CATALOG_VOICES]
    seen: list[str] = []

    for chapter_index in range(5):
        spans, cast = asyncio.run(
            director.direct_chapter(
                paragraphs=[
                    "林凡说道：“这一次，我不会再退让。”",
                    "夜色沉了下来。",
                ],
                available_voices=voices,
                book_cast=cast,
                chapter_index=chapter_index,
                narrator_voice_id="voice_narrator",
            )
        )
        dialogue = next(span for span in spans if span.is_dialogue)
        assert dialogue.speaker == "林凡"
        assert dialogue.voice_id
        seen.append(dialogue.voice_id)
        assert all(
            span.voice_id == "voice_narrator"
            for span in spans
            if not span.is_dialogue
        )

    assert set(seen) == {seen[0]}
    entry = next(item for item in cast if item.name == "林凡")
    assert entry.voice_id == seen[0]
    assert entry.lineCount == 5


class _StubLlmResponse:
    def __init__(self, content: str = "[]") -> None:
        self.status_code = 200
        self._content = content

    def json(self) -> dict:
        return {"choices": [{"message": {"content": self._content}}]}


class _RecordingLlmClient:
    def __init__(self, content: str = "[]") -> None:
        self.content = content
        self.requests: list[dict] = []

    async def post(self, url, json=None, headers=None):  # noqa: A002 - mirror httpx
        self.requests.append({"url": url, "json": json, "headers": headers})
        return _StubLlmResponse(self.content)


def _llm_config(**overrides) -> StudioConfig:
    values = {
        "llm_base_url": "http://llm.local/v1",
        "llm_api_key": "test-key",
        "llm_model": "director-model",
    }
    values.update(overrides)
    return StudioConfig(**values)


def test_prev_tail_paragraphs_are_read_only_llm_context():
    client = _RecordingLlmClient()
    director = ChapterDirector(_llm_config(), http_client=client)
    paragraphs = ["他推开门，走进房间。", "“你终于来了。”"]
    tail = ["上一章第一段。", "上一章第二段。", "上一章第三段。"]

    spans, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            prev_tail_paragraphs=tail,
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            chapter_index=3,
            narrator_voice_id="voice_narrator",
        )
    )

    assert len(spans) == len(extract_intact_spans(paragraphs)) == 2
    assert len(client.requests) == 1
    user_text = client.requests[0]["json"]["messages"][1]["content"]
    assert "【前章末尾上下文" in user_text
    for paragraph in tail:
        assert paragraph in user_text
    # Only the current chapter's two spans are numbered; the read-only tail is
    # never treated as an extra narration/dialogue span.
    assert re.findall(r"\[[QN]\d+\]", user_text) == ["[N0]", "[Q1]"]


def test_llm_can_shape_narration_emotion_and_pause():
    content = json.dumps(
        [
            {
                "q": 0,
                "emotion": "低沉克制",
                "vocal": "叹气",
                "pauseAfterMs": 480,
                "speaker": "坏人",
                "voice_id": "evil_voice",
            }
        ],
        ensure_ascii=False,
    )
    client = _RecordingLlmClient(content)
    director = ChapterDirector(_llm_config(), http_client=client)
    paragraphs = ["夜色沉了下来。", "林凡说道：“走吧。”"]

    spans, _cast = asyncio.run(
        director.direct_chapter(
            paragraphs=paragraphs,
            available_voices=[dict(voice) for voice in CATALOG_VOICES],
            book_cast=[CastEntry(name="林凡", gender="M", ageGroup="youth")],
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    narration = spans[0]
    assert narration.is_dialogue is False
    assert narration.speaker == NARRATOR
    assert narration.emotion == "低沉克制"
    assert narration.pause_after_ms == 480
    assert narration.vocal_tag == "[叹气]"
    assert narration.voice_id == "voice_narrator"
    assert narration.voice_id != "evil_voice"
    assert len(spans) == len(extract_intact_spans(paragraphs))


def test_director_reassigns_invalid_locked_voice():
    director = ChapterDirector(StudioConfig())
    voices = [dict(voice) for voice in CATALOG_VOICES]
    cast = [
        CastEntry(
            name="林凡",
            gender="M",
            ageGroup="youth",
            voice_id="ghost_cloud_voice",
            voiceName="旧云端音色",
            lockedByUser=True,
        )
    ]

    spans, cast = asyncio.run(
        director.direct_chapter(
            paragraphs=["林凡说道：“走吧。”"],
            available_voices=voices,
            book_cast=cast,
            chapter_index=0,
            narrator_voice_id="voice_narrator",
        )
    )

    entry = next(item for item in cast if item.name == "林凡")
    valid_ids = {voice["voice_id"] for voice in voices}
    assert entry.lockedByUser is False
    assert entry.voice_id in valid_ids
    assert entry.voice_id != "ghost_cloud_voice"
    dialogue = next(span for span in spans if span.is_dialogue)
    assert dialogue.voice_id == entry.voice_id


# ---------------------------------------------------------------------------
# Quality gate (CER + optional ASR)
# ---------------------------------------------------------------------------
def test_compute_cer_strips_punctuation_and_vocal_tags():
    assert normalize_asr_text(" [笑] 你好，世界！ ") == "你好世界"
    assert compute_cer("你好，世界！[叹气]", "你好世界") == 0.0
    assert compute_cer("他说：“走吧……”", "他说走吧") == 0.0
    assert compute_cer("你好世界", "你好世") == pytest.approx(0.25)
    assert compute_cer("你好世界", "你好世界啊") == pytest.approx(0.25)


def test_evaluate_asr_quality_flags_high_cer_and_accepts_exact_text():
    def exact(_audio: bytes) -> str:
        return "这是测试语音内容"

    assert evaluate_asr_quality(
        b"audio",
        "这是测试语音内容。",
        enabled=True,
        transcriber=exact,
    ) == ("ok", "")

    def wrong(_audio: bytes) -> str:
        return "完全错误的转录文本"

    flag, note = evaluate_asr_quality(
        b"audio",
        "这是测试语音内容。",
        enabled=True,
        transcriber=wrong,
        max_cer=0.25,
    )
    assert flag == "warn_asr"
    assert "cer=" in note


def test_evaluate_asr_quality_skips_short_and_degrades_safely(monkeypatch):
    calls: list[bytes] = []

    def transcriber(audio: bytes) -> str:
        calls.append(audio)
        return "完全错误的内容"

    # Fewer than eight effective characters: skipped without invoking ASR.
    assert evaluate_asr_quality(
        b"audio", "你好。", enabled=True, transcriber=transcriber
    ) == ("ok", "")
    assert calls == []

    # Disabled: safe no-op.
    assert evaluate_asr_quality(
        b"audio", "这是测试语音内容。", enabled=False, transcriber=transcriber
    ) == ("ok", "")
    assert calls == []

    # Missing optional dependency: safe no-op instead of raising.
    def missing_model(_name: str, *_args, **_kwargs):
        raise ImportError("faster_whisper is unavailable")

    monkeypatch.setattr(
        quality_gate_module, "_load_whisper_model", missing_model
    )
    assert evaluate_asr_quality(
        b"audio", "这是测试语音内容。", enabled=True
    ) == ("ok", "")

    # A failing transcriber must never break synthesis.
    def broken(_audio: bytes) -> str:
        raise RuntimeError("decoder failed")

    assert evaluate_asr_quality(
        b"audio", "这是测试语音内容。", enabled=True, transcriber=broken
    ) == ("ok", "")


# ---------------------------------------------------------------------------
# StudioWorker
# ---------------------------------------------------------------------------
def test_worker_two_chapters_reuse_prev_tail_and_cast(
    tmp_path, fast_audio, monkeypatch
):
    captured: list[str] = []

    async def fake_call(self, text, known_characters, roster):
        captured.append(text)
        return []

    monkeypatch.setattr(ChapterDirector, "_call_llm", fake_call)

    config, store, _provider, worker = _new_worker(
        tmp_path,
        llm_base_url="http://llm.local/v1",
        llm_api_key="test-key",
        llm_model="director-model",
    )
    chapters = [
        {
            "title": "第一章 重逢",
            "paragraphs": [
                "林凡说道：“你终于来了。”",
                "苏婉说道：“我等你很久了。”",
            ],
        },
        {
            "title": "第二章 夜探",
            "paragraphs": [
                "林凡说道：“外面有人。”",
                "苏婉说道：“是谁？”",
            ],
        },
    ]
    book_hash, seeded = _seed_book(store, chapters)
    first_digest = seeded[0][0]
    second_digest = seeded[1][0]

    asyncio.run(worker.process_chapter(book_hash, first_digest))
    asyncio.run(worker.process_chapter(book_hash, second_digest))

    first_manifest = store.load_manifest(book_hash, first_digest)
    second_manifest = store.load_manifest(book_hash, second_digest)
    assert first_manifest is not None
    assert second_manifest is not None
    assert len(first_manifest["segments"]) == len(
        extract_intact_spans(chapters[0]["paragraphs"])
    )
    assert len(second_manifest["segments"]) == len(
        extract_intact_spans(chapters[1]["paragraphs"])
    )

    def dialogue_voice(manifest: dict, speaker: str) -> str:
        matching = [
            segment
            for segment in manifest["segments"]
            if segment.get("isDialogue") and segment.get("speaker") == speaker
        ]
        assert matching, f"missing dialogue for {speaker}"
        return str(matching[0]["voiceId"])

    lin_first = dialogue_voice(first_manifest, "林凡")
    lin_second = dialogue_voice(second_manifest, "林凡")
    su_first = dialogue_voice(first_manifest, "苏婉")
    su_second = dialogue_voice(second_manifest, "苏婉")
    assert lin_first
    assert lin_first == lin_second
    assert su_first
    assert su_first == su_second
    assert lin_first != su_first

    cast = {entry.name: entry for entry in worker.cast_store.load_cast(book_hash)}
    assert cast["林凡"].voice_id == lin_first
    assert cast["苏婉"].voice_id == su_first
    assert cast["林凡"].lineCount >= 2
    assert cast["林凡"].lastSeenChapterIndex == 1

    context_blocks = [
        text for text in captured if "【前章末尾上下文" in text
    ]
    assert context_blocks
    context = context_blocks[0]
    for paragraph in chapters[0]["paragraphs"]:
        assert paragraph in context
    assert "[N0]" in context
    assert "[Q1]" in context


def test_worker_asr_check_retries_and_marks_warn_asr(tmp_path, fast_audio):
    transcribed: list[bytes] = []

    def transcriber(audio: bytes) -> str:
        transcribed.append(audio)
        return "完全错误的转录文本"

    _config_value, store, provider, worker = _new_worker(
        tmp_path,
        asr_transcriber=transcriber,
        asr_check_enabled=True,
        asr_check_model="tiny",
        asr_check_max_cer=0.25,
        max_quality_retries=2,
    )
    book_hash, seeded = _seed_book(
        store,
        [
            {
                "title": "第一章 语音检查",
                "paragraphs": ["这是用于语音识别检查的测试句子。"],
            }
        ],
    )
    digest = seeded[0][0]

    asyncio.run(worker.process_chapter(book_hash, digest))

    assert len(provider.calls) == 3
    assert len(transcribed) == 3
    assert all(audio[:4] == b"OggS" for audio in transcribed)

    manifest = store.load_manifest(book_hash, digest)
    assert manifest is not None
    assert manifest["warnCount"] == 1
    segment = manifest["segments"][0]
    assert segment["qualityFlag"] == "warn_asr"
    assert "cer=" in segment["qualityNote"]


# ---------------------------------------------------------------------------
# FastAPI routes
# ---------------------------------------------------------------------------
def test_root_serves_webui_and_json_summary(tmp_path):
    app, _config_value = _make_app(tmp_path)

    with TestClient(app) as client:
        html = client.get("/")
        assert html.status_code == 200
        assert "text/html" in html.headers["content-type"]
        assert "Breeze Studio" in html.text
        assert "任务队列" in html.text
        assert "剧本精修台" in html.text
        assert "音色烘焙" in html.text
        assert "X-Studio-Token" in html.text

        summary = client.get("/", headers={"Accept": "application/json"})
        assert summary.status_code == 200
        assert summary.headers["content-type"].startswith("application/json")
        body = summary.json()
        assert body["service"] == "breeze-studio"
        assert body["provider"] == "fake"
        assert body["status"] == "ok"


def test_dashboard_queue_and_retry_routes(tmp_path, fast_audio):
    app, _config_value = _make_app(tmp_path)
    book_hash, seeded = _seed_book(
        app.state.pack_store,
        [
            {
                "title": "第一章 初入山门",
                "paragraphs": ["山门之外，云海翻涌。"],
            }
        ],
    )
    digest = seeded[0][0]

    with TestClient(app) as client:
        books = client.get("/api/studio/books")
        assert books.status_code == 200
        items = books.json()["books"]
        assert len(items) == 1
        assert items[0]["bookHash"] == book_hash
        assert items[0]["total"] == 1
        assert items[0]["pending"] == 1
        assert items[0]["ready"] == 0
        assert items[0]["failed"] == 0
        assert items[0]["warnCount"] == 0

        chapters = client.get(f"/api/studio/books/{book_hash}/chapters")
        assert chapters.status_code == 200
        chapters_body = chapters.json()
        assert chapters_body["bookHash"] == book_hash
        assert chapters_body["total"] == 1
        assert chapters_body["ready"] == 0
        assert chapters_body["chapters"][0]["contentDigest"] == digest
        assert chapters_body["chapters"][0]["status"] == "pending"

        paused = client.post("/api/studio/queue/pause")
        assert paused.status_code == 200
        assert paused.json() == {"paused": True}
        assert app.state.worker.is_paused is True

        resumed = client.post("/api/studio/queue/resume")
        assert resumed.status_code == 200
        assert resumed.json() == {"paused": False}
        assert app.state.worker.is_paused is False

        retried = client.post(
            f"/api/studio/books/{book_hash}/chapters/{digest}/retry"
        )
        assert retried.status_code == 200
        assert retried.json()["requeued"] is True
        assert retried.json()["status"] == "pending"

        missing = client.post(
            f"/api/studio/books/{book_hash}/chapters/deadbeefdeadbeef/retry"
        )
        assert missing.status_code == 404


def test_cast_routes_round_trip_and_alias_merge(tmp_path):
    app, _config_value = _make_app(tmp_path)
    book_hash = hashlib.md5(b"https://example.com/books/cast").hexdigest()

    payload = {
        "bookHash": book_hash,
        "bookUrl": "https://example.com/books/cast",
        "cast": [
            {
                "name": "林凡",
                "gender": "M",
                "ageGroup": "youth",
                "voiceId": "voice_lin",
                "voiceName": "清朗少年",
                "lockedByUser": True,
                "lineCount": 2,
                "lastSeenChapterIndex": 1,
                "aliases": ["林兄"],
            },
            {
                "name": "林小凡",
                "gender": "M",
                "ageGroup": "youth",
                "voiceId": "ghost_cloud_voice",
                "voiceName": "云端旧音色",
                "lockedByUser": True,
                "lineCount": 3,
                "lastSeenChapterIndex": 4,
                "aliases": ["小凡"],
            },
        ],
        "pronunciationMap": {"行": "xíng", "重": "chóng"},
    }

    with TestClient(app) as client:
        put = client.put(f"/api/studio/books/{book_hash}/cast", json=payload)
        assert put.status_code == 200, put.text
        body = put.json()
        entries = {entry["name"]: entry for entry in body["cast"]}
        assert entries["林凡"]["lockedByUser"] is True
        assert entries["林凡"]["voice_id"] == "voice_lin"
        assert entries["林小凡"]["lockedByUser"] is False
        assert entries["林小凡"]["voice_id"] == ""
        assert body["pronunciationMap"] == {"行": "xíng", "重": "chóng"}

        fetched = client.get(f"/api/studio/books/{book_hash}/cast")
        assert fetched.status_code == 200
        fetched_entries = {
            entry["name"]: entry for entry in fetched.json()["cast"]
        }
        assert fetched_entries["林小凡"]["voice_id"] == ""
        assert fetched_entries["林凡"]["voice_id"] == "voice_lin"

        merged = client.post(
            f"/api/studio/books/{book_hash}/cast/merge-alias",
            json={"primaryName": "林凡", "aliasName": "林小凡"},
        )
        assert merged.status_code == 200, merged.text
        merged_body = merged.json()
        assert len(merged_body["cast"]) == 1
        merged_entry = merged_body["cast"][0]
        assert merged_entry["name"] == "林凡"
        assert "林小凡" in merged_entry["aliases"]
        assert merged_entry["lineCount"] == 5
        assert merged_entry["lastSeenChapterIndex"] == 4

        invalid = client.get("/api/studio/books/not-a-hash/cast")
        assert invalid.status_code == 400


def test_segment_regen_route_updates_pack(tmp_path, fast_audio):
    app, _config_value = _make_app(tmp_path)
    book_hash, seeded = _seed_book(
        app.state.pack_store,
        [
            {
                "title": "第一章 重生成",
                "paragraphs": ["第一段旁白内容。", "第二段旁白内容。"],
            }
        ],
    )
    digest = seeded[0][0]
    store = app.state.pack_store

    asyncio.run(app.state.worker.process_chapter(book_hash, digest))
    manifest = store.load_manifest(book_hash, digest)
    assert manifest is not None
    assert len(manifest["segments"]) == 2

    target = manifest["segments"][1]
    other = manifest["segments"][0]
    target_id = str(target["segmentId"])
    other_id = str(other["segmentId"])
    original_text = str(target["text"])
    original_tts = str(target["ttsText"])
    original_seed = int(target["seed"])
    old_version = int(manifest["packVersion"])

    target_path = store.segment_path(book_hash, digest, target_id)
    other_path = store.segment_path(book_hash, digest, other_id)
    old_target_audio = target_path.read_bytes()
    old_other_audio = other_path.read_bytes()

    # Seed a warning on a different segment so ``warnCount`` must be recomputed.
    other["qualityFlag"] = "warn_speed"
    other["qualityNote"] = "manual warning"
    manifest["warnCount"] = 1
    store.save_manifest_atomic(book_hash, digest, manifest)

    with TestClient(app) as client:
        response = client.post(
            f"/api/studio/packs/{book_hash}/{digest}/segments/{target_id}/regen",
            json={
                "speaker": "林凡",
                "voiceId": "voice_lin",
                "emotion": "低沉压抑",
                "vocalTag": "[叹气]",
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["packVersion"] >= old_version + 1
        assert body["warnCount"] == 1

        segment = body["segment"]
        assert segment["segmentId"] == target_id
        assert segment["text"] == original_text
        assert segment["ttsText"].startswith("[叹气]")
        assert segment["ttsText"] == f"[叹气]{original_tts.lstrip()}"
        assert segment["vocalTag"] == "[叹气]"
        assert segment["speaker"] == "林凡"
        assert segment["voiceId"] == "voice_lin"
        assert segment["emotion"] == "低沉压抑"
        assert segment["seed"] == original_seed + 1
        assert body["segmentAudioUrl"].endswith(
            f"/segments/{target_id}.opus?v={body['packVersion']}"
        )

        updated = store.load_manifest(book_hash, digest)
        assert updated is not None
        assert updated["packVersion"] == body["packVersion"]
        assert updated["warnCount"] == 1
        by_id = {
            str(item["segmentId"]): item for item in updated["segments"]
        }
        assert by_id[target_id]["text"] == original_text
        assert by_id[target_id]["qualityFlag"] == "ok"
        assert by_id[other_id]["qualityFlag"] == "warn_speed"

        assert target_path.read_bytes() != old_target_audio
        assert other_path.read_bytes() == old_other_audio

        audio = client.get(
            f"/api/studio/packs/{book_hash}/{digest}/segments/{target_id}.opus"
        )
        assert audio.status_code == 200
        assert audio.headers["content-type"].split(";")[0] == "audio/ogg"
        assert audio.content == target_path.read_bytes()

        missing = client.post(
            f"/api/studio/packs/{book_hash}/{digest}/segments/seg_999/regen",
            json={},
        )
        assert missing.status_code == 404


def test_studio_token_is_enforced(tmp_path):
    app, _config_value = _make_app(tmp_path, token="s3cret")

    with TestClient(app) as client:
        # GET / and /health stay public so the WebUI can bootstrap.
        assert client.get("/").status_code == 200
        assert client.get("/health").status_code == 200

        assert client.get("/api/studio/books").status_code == 401
        assert (
            client.get(
                "/api/studio/books", headers={"X-Studio-Token": "wrong"}
            ).status_code
            == 401
        )
        assert (
            client.get(
                "/api/studio/books", headers={"X-Studio-Token": "s3cret"}
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/studio/books", headers={"xi-api-key": "s3cret"}
            ).status_code
            == 200
        )

        assert client.post("/api/studio/queue/pause").status_code == 401
        allowed = client.post(
            "/api/studio/queue/pause", headers={"X-Studio-Token": "s3cret"}
        )
        assert allowed.status_code == 200
        assert allowed.json() == {"paused": True}
