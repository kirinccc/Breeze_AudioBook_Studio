"""Batch 2 acceptance tests: on-demand registry casting and regen-all order.

Everything here is hermetic: the registry is an in-memory fake, the engine
reloader is a recorder and segment synthesis is stubbed.  No real network,
FFmpeg or ``breeze-server`` process is required.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import httpx
import pytest

import app.desktop_api as desktop_api  # noqa: F401 - import surface check
from app.config import StudioConfig
from app.main import create_app
from app.pipeline import director as director_module
from app.pipeline.worker import StudioWorker
from app.store.cast_store import CastStore
from app.store.pack_store import PackStore
from app.store.voice_store import VoiceStore

REGISTRY_URL = "https://registry.test/registry.json"
DESKTOP_SECRET = "registry-ondemand-secret"
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class _FakeProvider:
    provider_name = "fake"

    async def health(self) -> dict[str, Any]:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict[str, Any]]:
        return []

    async def synthesize_pcm(self, *args: Any, **kwargs: Any) -> bytes:
        return b"\x00\x00" * 1024


class _FakeRegistry:
    """In-memory registry whose installer records every call."""

    def __init__(
        self,
        entries: list[dict[str, Any]],
        voice_store: VoiceStore,
        *,
        failing: set[str] | None = None,
    ) -> None:
        self._entries = [dict(entry) for entry in entries]
        self.voice_store = voice_store
        self.failing = set(failing or ())
        self.install_calls: list[list[str]] = []
        self.fetch_calls: list[list[str]] = []

    @property
    def voices(self) -> list[dict[str, Any]]:
        return [dict(entry) for entry in self._entries]

    async def fetch_registries(
        self, urls: list[str] | tuple[str, ...], **_kwargs: Any
    ) -> dict[str, Any]:
        self.fetch_calls.append(list(urls))
        return {
            "voices": self.voices,
            "packs": [],
            "source_errors": [],
            "compatible": True,
            "engine_compat": "breeze-tts-2",
            "updated_at": "2026-12-05T12:00:00Z",
        }

    def diff_with_local(
        self,
        entries: list[dict[str, Any]],
        local_voices: Any = None,
    ) -> list[dict[str, Any]]:
        del local_voices
        results: list[dict[str, Any]] = []
        for entry in entries:
            item = dict(entry)
            voice_id = str(item.get("voice_id") or "")
            installed = bool(
                self.voice_store.get_voice(voice_id)
                or (self.voice_store.voices_dir / f"{voice_id}.breeze").is_file()
            )
            item["status"] = "installed" if installed else "not_installed"
            item["compatible"] = item.get("compatible", True)
            results.append(item)
        return results

    def _write_installed(self, voice_id: str) -> None:
        entry = next(
            (
                item
                for item in self._entries
                if str(item.get("voice_id") or "") == voice_id
            ),
            {},
        )
        self.voice_store.save_voice_metadata(
            voice_id,
            str(entry.get("name") or voice_id),
            str(entry.get("description") or ""),
            **{
                "source": "registry",
                "registry_version": str(entry.get("version") or "1.0.0"),
                "gender": str(entry.get("gender") or "U"),
                "age": str(entry.get("age") or "adult"),
                "is_narrator": bool(entry.get("is_narrator")),
                "timbre_tags": list(entry.get("timbre_tags") or []),
                "persona_tags": list(entry.get("persona_tags") or []),
                "genres": list(entry.get("genres") or []),
                "pack_name": str(entry.get("pack_name") or ""),
            },
        )
        (self.voice_store.voices_dir / f"{voice_id}.breeze").write_bytes(
            f"BREEZE-{voice_id}".encode("utf-8")
        )

    async def install_voices(
        self,
        voice_ids: list[str] | tuple[str, ...],
        *,
        urls: list[str] | tuple[str, ...] = (),
        **_kwargs: Any,
    ) -> dict[str, Any]:
        del urls
        requested = list(voice_ids)
        self.install_calls.append(requested)
        installed: list[str] = []
        failed: list[dict[str, str]] = []
        for voice_id in requested:
            if voice_id in self.failing:
                failed.append(
                    {"voice_id": voice_id, "error": "simulated download timeout"}
                )
                continue
            self._write_installed(voice_id)
            installed.append(voice_id)
        return {
            "installed": installed,
            "updated": [],
            "skipped": [],
            "failed": failed,
            "needs_restart": bool(installed),
        }


class _FakeReloader:
    def __init__(self, *, restartable: bool = True) -> None:
        self.restartable = restartable
        self.calls: list[dict[str, Any]] = []

    def can_auto_restart(self) -> bool:
        return self.restartable

    async def graceful_restart(
        self,
        *,
        wait_ready: bool = True,
        expected_voice_ids: list[str] | tuple[str, ...] = (),
        **_kwargs: Any,
    ) -> dict[str, Any]:
        expected = list(expected_voice_ids)
        self.calls.append(
            {"wait_ready": bool(wait_ready), "expected_voice_ids": expected}
        )
        if not self.restartable:
            return {
                "restarted": False,
                "reason": "unmanaged_engine",
                "loaded_voice_ids": [],
                "missing_voice_ids": expected,
            }
        return {
            "restarted": True,
            "loaded_voice_ids": expected,
            "missing_voice_ids": [],
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _run(coro: Any, timeout: float = 60.0) -> Any:
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))


def _local_narrators() -> list[dict[str, Any]]:
    return [
        {
            "voice_id": "local_narrator_m",
            "name": "旁白·沉稳男声",
            "description": "沉稳厚重的旁白男声",
            "voice_type": "personal",
            "gender": "M",
            "ageGroup": "adult",
            "is_narrator": True,
        },
        {
            "voice_id": "local_narrator_f",
            "name": "旁白·温柔女声",
            "description": "温柔清澈的旁白女声",
            "voice_type": "personal",
            "gender": "F",
            "ageGroup": "adult",
            "is_narrator": True,
        },
    ]


def _registry_entry(
    voice_id: str,
    *,
    gender: str,
    age: str = "adult",
    name: str,
    persona: list[str] | None = None,
    timbre: list[str] | None = None,
    genres: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "voice_id": voice_id,
        "version": "1.0.0",
        "name": name,
        "description": f"在线演播音色 {name}",
        "gender": gender,
        "age": age,
        "category": "character",
        "language": "zh",
        "is_narrator": False,
        "timbre_tags": list(timbre or []),
        "persona_tags": list(persona or []),
        "genres": list(genres or []),
        "pack_name": "xianxia_cast",
        "pack_ids": ["xianxia_cast"],
        "origin_type": "design_curated",
        "compatible": True,
        "sample_url": "https://registry.test/samples/sample.opus",
    }


def _registry_characters() -> list[dict[str, Any]]:
    return [
        _registry_entry(
            "reg_m_sword",
            gender="M",
            name="剑客·冷峻低沉",
            persona=["冷峻", "克制"],
            timbre=["低沉"],
            genres=["古风"],
        ),
        _registry_entry(
            "reg_m_scholar",
            gender="M",
            name="公子·温润清朗",
            persona=["温润"],
            timbre=["清朗"],
            genres=["古风"],
        ),
        _registry_entry(
            "reg_f_ice",
            gender="F",
            name="师姐·清冷出尘",
            persona=["清冷"],
            timbre=["清脆"],
            genres=["古风"],
        ),
        _registry_entry(
            "reg_f_sweet",
            gender="F",
            age="youth",
            name="少女·元气活泼",
            persona=["活泼"],
            timbre=["甜美"],
            genres=["都市"],
        ),
        _registry_entry(
            "reg_f_gentle",
            gender="F",
            name="女子·温柔知性",
            persona=["温柔"],
            timbre=["圆润"],
            genres=["都市"],
        ),
    ]


def _make_worker(
    tmp_path: Path,
    *,
    catalog: list[dict[str, Any]],
    registry_entries: list[dict[str, Any]] | None = None,
    failing: set[str] | None = None,
    llm_base_url: str = "",
    prefetch_chapters: int = 0,
) -> SimpleNamespace:
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        chapter_title_announce=False,
        max_segment_chars=150,
        tts_parallel_slots=1,
        max_quality_retries=0,
        asr_check_mode="off",
        director_prefetch_chapters=prefetch_chapters,
        llm_base_url=llm_base_url,
        voice_registry_urls=(
            [REGISTRY_URL] if registry_entries is not None else []
        ),
    )
    voice_store = VoiceStore(
        config.resolved_voices_dir(), config.resolved_seed_wavs_dir()
    )
    voice_store.save_catalog([dict(entry) for entry in catalog])
    pack_store = PackStore(config.resolved_data_dir())
    cast_store = CastStore(pack_store.data_dir)
    registry = (
        _FakeRegistry(registry_entries, voice_store, failing=failing)
        if registry_entries is not None
        else None
    )
    reloader = _FakeReloader()
    worker = StudioWorker(
        pack_store,
        _FakeProvider(),
        voice_store,
        None,
        config,
        cast_store=cast_store,
        registry_store=registry,
        engine_reloader=reloader,
    )
    return SimpleNamespace(
        config=config,
        voice_store=voice_store,
        pack_store=pack_store,
        cast_store=cast_store,
        registry=registry,
        reloader=reloader,
        worker=worker,
    )


def _seed_book(
    pack_store: PackStore,
    chapters: list[dict[str, Any]],
    *,
    book_hash: str,
    book_title: str = "按需拉取测试书",
) -> SimpleNamespace:
    book_url = f"local://{book_hash}"
    entries: list[dict[str, Any]] = []
    digests: list[str] = []
    for index, chapter in enumerate(chapters):
        title = str(chapter.get("title") or f"第 {index + 1} 章")
        paragraphs = [str(item) for item in chapter.get("paragraphs") or []]
        digest = hashlib.md5(
            (title + "|" + "\n".join(paragraphs)).encode("utf-8")
        ).hexdigest()
        pack_store.save_source(
            book_hash,
            digest,
            {
                "schemaVersion": 2,
                "bookUrl": book_url,
                "bookTitle": book_title,
                "bookHash": book_hash,
                "chapterUrl": f"{book_url}#ch-{index}",
                "chapterIndex": index,
                "chapterTitle": title,
                "paragraphs": paragraphs,
                "contentDigest": digest,
                "includesTitle": False,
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
                "chapterUrl": f"{book_url}#ch-{index}",
                "chapterTitle": title,
            }
        )
        digests.append(digest)
    pack_store.upsert_job_and_chapters(
        f"job_{book_hash[:10]}", book_hash, book_url, entries, book_title
    )
    for index, chapter in enumerate(chapters):
        status = str(chapter.get("status") or "pending")
        if status != "pending":
            pack_store.update_chapter_progress(
                book_hash, digests[index], status=status
            )
    return SimpleNamespace(book_hash=book_hash, digests=digests)


def _stub_synthesis(worker: StudioWorker) -> list[str]:
    calls: list[str] = []

    async def fake_synthesize(segment, **_kwargs):
        calls.append(str(segment.voiceId))
        return {
            "opus": b"OggS" + str(segment.voiceId).encode("utf-8"),
            "durationMs": 500,
            "seed": 42,
            "qualityFlag": "ok",
        }

    worker._synthesize_segment = fake_synthesize  # type: ignore[method-assign]
    return calls


def _cast_entries() -> list[dict[str, Any]]:
    return [
        {
            "name": "周寒",
            "gender": "M",
            "ageGroup": "adult",
            "persona": "冷峻",
            "personaTags": ["冷峻"],
            "timbreTags": ["低沉"],
            "lockedByUser": False,
            "aliases": [],
            "lineCount": 1,
        },
        {
            "name": "苏婉",
            "gender": "F",
            "ageGroup": "adult",
            "persona": "清冷",
            "personaTags": ["清冷"],
            "timbreTags": ["清脆"],
            "lockedByUser": False,
            "aliases": [],
            "lineCount": 1,
        },
        {
            "name": "阿宁",
            "gender": "F",
            "ageGroup": "youth",
            "persona": "活泼",
            "personaTags": ["活泼"],
            "timbreTags": ["甜美"],
            "lockedByUser": False,
            "aliases": [],
            "lineCount": 1,
        },
    ]


_THREE_CHARACTER_PARAGRAPHS = [
    "周寒说道：“此地不宜久留。”",
    "苏婉说道：“我们已经没有退路了。”",
    "阿宁说道：“我怕黑。”",
]


# ---------------------------------------------------------------------------
# T5 -- local voices always win when the local match is good
# ---------------------------------------------------------------------------
def test_t5_local_priority_never_downloads_or_restarts(tmp_path: Path) -> None:
    local_male = {
        "voice_id": "local_male_cold",
        "name": "男主·冷峻低沉",
        "description": "低沉磁性、冷峻克制的成年男声",
        "voice_type": "personal",
        "gender": "M",
        "ageGroup": "adult",
        "persona_tags": ["冷峻"],
        "timbre_tags": ["低沉"],
        "genres": ["古风"],
    }
    env = _make_worker(
        tmp_path,
        catalog=[*_local_narrators(), local_male],
        registry_entries=_registry_characters(),
    )
    _stub_synthesis(env.worker)
    book_hash = hashlib.md5(b"local://t5-local-priority").hexdigest()
    book = _seed_book(
        env.pack_store,
        [
            {
                "title": "第一章 本地优先",
                "paragraphs": ["周寒说道：“此地不宜久留。”"],
            }
        ],
        book_hash=book_hash,
    )
    env.cast_store.save_cast(book_hash, _cast_entries()[:1])

    async def scenario() -> None:
        await env.worker.process_chapter(book_hash, book.digests[0])

    _run(scenario())

    plan = env.pack_store.load_plan(book_hash, book.digests[0])
    assert plan is not None
    speakers = {
        segment["speaker"]: segment["voiceId"]
        for segment in plan["segments"]
        if segment.get("isDialogue")
    }
    assert speakers["周寒"] == "local_male_cold"
    assert env.registry.install_calls == []
    assert env.reloader.calls == []


# ---------------------------------------------------------------------------
# T6 -- one batched download + one waited restart, then zero for chapter 2
# ---------------------------------------------------------------------------
def test_t6_missing_voices_are_batched_and_restart_once(tmp_path: Path) -> None:
    env = _make_worker(
        tmp_path,
        catalog=_local_narrators(),
        registry_entries=_registry_characters(),
    )
    _stub_synthesis(env.worker)
    book_hash = hashlib.md5(b"local://t6-batch-download").hexdigest()
    book = _seed_book(
        env.pack_store,
        [
            {
                "title": "第一章 初次登场",
                "paragraphs": _THREE_CHARACTER_PARAGRAPHS,
            },
            {
                "title": "第二章 再次登场",
                "paragraphs": _THREE_CHARACTER_PARAGRAPHS,
            },
        ],
        book_hash=book_hash,
    )
    env.cast_store.save_cast(book_hash, _cast_entries())

    async def scenario() -> None:
        await env.worker.process_chapter(book_hash, book.digests[0])
        await env.worker.process_chapter(book_hash, book.digests[1])

    _run(scenario())

    # The whole chapter needed exactly one download batch and one waited restart.
    assert len(env.registry.install_calls) == 1
    downloaded = env.registry.install_calls[0]
    assert len(downloaded) == 3
    assert len(set(downloaded)) == 3
    assert len(env.reloader.calls) == 1
    assert env.reloader.calls[0]["wait_ready"] is True
    assert set(env.reloader.calls[0]["expected_voice_ids"]) == set(downloaded)

    plan_a = env.pack_store.load_plan(book_hash, book.digests[0])
    plan_b = env.pack_store.load_plan(book_hash, book.digests[1])
    assert plan_a is not None and plan_b is not None
    assert {segment["voiceId"] for segment in plan_a["segments"]} & set(downloaded)
    # Chapter two re-used the now-local voices: no extra download/restart.
    assert {segment["voiceId"] for segment in plan_b["segments"]} <= set(
        downloaded
    ) | {item["voice_id"] for item in _local_narrators()}
    assert env.pack_store.get_chapter_status(
        book_hash, book.digests[0]
    )["status"] == "ready"
    assert env.pack_store.get_chapter_status(
        book_hash, book.digests[1]
    )["status"] == "ready"


# ---------------------------------------------------------------------------
# T7 -- prefetch plans online voices but only process_chapter downloads them
# ---------------------------------------------------------------------------
def test_t7_prefetch_never_downloads_or_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _no_llm(self, *_args: Any, **_kwargs: Any) -> list[Any]:
        return []

    monkeypatch.setattr(
        director_module.ChapterDirector, "_call_llm", _no_llm
    )
    env = _make_worker(
        tmp_path,
        catalog=_local_narrators(),
        registry_entries=_registry_characters(),
        llm_base_url="http://llm.local/v1",
        prefetch_chapters=1,
    )
    _stub_synthesis(env.worker)
    book_hash = hashlib.md5(b"local://t7-prefetch").hexdigest()
    book = _seed_book(
        env.pack_store,
        [
            {
                "title": "第一章 已完成",
                "paragraphs": ["周寒说道：“此地不宜久留。”"],
                "status": "ready",
            },
            {
                "title": "第二章 预导演",
                "paragraphs": ["周寒说道：“我们走。”"],
            },
        ],
        book_hash=book_hash,
    )
    env.cast_store.save_cast(book_hash, _cast_entries()[:1])

    async def scenario() -> None:
        await env.worker._prefetch_loop(book_hash, book.digests[0])
        prefetched = env.pack_store.load_plan(book_hash, book.digests[1])
        assert prefetched is not None
        prefetched_voices = {
            segment["voiceId"] for segment in prefetched["segments"]
        }
        assert any(voice_id.startswith("reg_") for voice_id in prefetched_voices)
        # Pre-director planning must stay side-effect free.
        assert env.registry.install_calls == []
        assert env.reloader.calls == []

        await env.worker.process_chapter(book_hash, book.digests[1])

    _run(scenario())

    # The next chapter finally installs the missing voice and waits once.
    assert len(env.registry.install_calls) == 1
    assert len(env.reloader.calls) == 1
    assert env.reloader.calls[0]["wait_ready"] is True


# ---------------------------------------------------------------------------
# T8 -- download failure degrades consistently, archived ids stay valid
# ---------------------------------------------------------------------------
def test_t8_download_failure_falls_back_and_keeps_archived_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_fallback = {
        "voice_id": "local_male_elder",
        "name": "老者·沧桑低沉",
        "description": "沧桑低沉的老年男声",
        "voice_type": "personal",
        "gender": "M",
        "ageGroup": "elder",
        "persona_tags": ["沧桑"],
        "timbre_tags": ["沙哑"],
    }
    archived = {
        "voice_id": "voice_archived_old",
        "name": "旧书旁白（已归档）",
        "description": "旧书已经绑定的归档音色",
        "voice_type": "personal",
        "gender": "M",
        "ageGroup": "adult",
        "archived": True,
    }
    env = _make_worker(
        tmp_path,
        catalog=[*_local_narrators(), local_fallback, archived],
        registry_entries=_registry_characters(),
        failing={"reg_m_sword"},
    )
    synth_calls = _stub_synthesis(env.worker)
    book_hash = hashlib.md5(b"local://t8-fallback").hexdigest()
    book = _seed_book(
        env.pack_store,
        [
            {
                "title": "第一章 下载失败",
                "paragraphs": ["周寒说道：“此地不宜久留。”"],
            }
        ],
        book_hash=book_hash,
    )
    env.cast_store.save_cast(book_hash, _cast_entries()[:1])

    captured_valid_ids: list[set[str]] = []
    original_merge = env.cast_store.merge_cast

    def spy_merge(book_hash_arg, incoming, *, valid_voice_ids=None, persist=True):
        captured_valid_ids.append(set(valid_voice_ids or ()))
        return original_merge(
            book_hash_arg,
            incoming,
            valid_voice_ids=valid_voice_ids,
            persist=persist,
        )

    monkeypatch.setattr(env.cast_store, "merge_cast", spy_merge)

    async def scenario() -> None:
        await env.worker.process_chapter(book_hash, book.digests[0])

    _run(scenario())

    plan = env.pack_store.load_plan(book_hash, book.digests[0])
    manifest = env.pack_store.load_manifest(book_hash, book.digests[0])
    assert plan is not None and manifest is not None
    by_speaker = {
        segment["speaker"]: segment["voiceId"] for segment in plan["segments"]
    }
    assert by_speaker["周寒"] == "local_male_elder"
    assert all(
        segment["voiceId"] != "reg_m_sword"
        for segment in manifest["segments"]
        if segment["speaker"] == "周寒"
    )
    assert synth_calls and all(voice_id != "reg_m_sword" for voice_id in synth_calls)

    entries = {
        entry.name: entry for entry in env.cast_store.load_cast(book_hash)
    }
    assert entries["周寒"].voice_id == "local_male_elder"
    assert entries["周寒"].lockedByUser is False
    # Red line A: archived ids must remain part of merge_cast's valid set.
    assert captured_valid_ids
    assert any(
        "voice_archived_old" in valid_ids for valid_ids in captured_valid_ids
    )
    # A lock from an older book that is bound to that archived voice survives
    # the next cross-chapter cast merge unchanged.
    merged = env.cast_store.merge_cast(
        book_hash,
        [
            {
                "name": "旧书角色",
                "gender": "M",
                "ageGroup": "adult",
                "voice_id": "voice_archived_old",
                "voiceName": "旧书旁白（已归档）",
                "lockedByUser": True,
            }
        ],
        valid_voice_ids=captured_valid_ids[-1],
    )
    old_book_entry = next(
        entry for entry in merged if entry.name == "旧书角色"
    )
    assert old_book_entry.voice_id == "voice_archived_old"
    assert old_book_entry.lockedByUser is True
    assert env.pack_store.get_chapter_status(
        book_hash, book.digests[0]
    )["status"] == "ready"


# ---------------------------------------------------------------------------
# T9 -- regen-all downloads/loads before locking; failures never pollute cast
# ---------------------------------------------------------------------------
def _manifest_segment(
    segment_id: str, *, speaker: str, voice_id: str, text: str
) -> dict[str, Any]:
    return {
        "segmentId": segment_id,
        "paragraphIndex": 0,
        "segmentIndex": int(segment_id.rsplit("_", 1)[-1]),
        "isLastInParagraph": True,
        "charOffsetInParagraph": 0,
        "charLength": len(text),
        "text": text,
        "ttsText": text,
        "isDialogue": True,
        "speaker": speaker,
        "voiceId": voice_id,
        "voiceName": voice_id,
        "emotion": "",
        "vocalTag": "",
        "seed": 42,
        "audioFile": f"{segment_id}.opus",
        "durationMs": 500,
        "pauseAfterMs": 0,
        "qualityFlag": "ok",
        "qualityNote": "",
    }


def _seed_ready_chapter(
    env: SimpleNamespace,
    book_hash: str,
    *,
    title: str,
    index: int,
    segments: list[dict[str, Any]],
) -> str:
    book_url = f"local://{book_hash}"
    paragraphs = [segment["text"] for segment in segments]
    digest = hashlib.md5(
        (title + "|" + "\n".join(paragraphs)).encode("utf-8")
    ).hexdigest()
    env.pack_store.save_source(
        book_hash,
        digest,
        {
            "schemaVersion": 2,
            "bookUrl": book_url,
            "bookTitle": "换声联动测试书",
            "bookHash": book_hash,
            "chapterUrl": f"{book_url}#ch-{index}",
            "chapterIndex": index,
            "chapterTitle": title,
            "paragraphs": paragraphs,
            "contentDigest": digest,
            "includesTitle": False,
        },
    )
    env.pack_store.save_manifest_atomic(
        book_hash,
        digest,
        {
            "schemaVersion": 2,
            "packVersion": 1,
            "bookUrl": book_url,
            "bookHash": book_hash,
            "chapterUrl": f"{book_url}#ch-{index}",
            "chapterIndex": index,
            "chapterTitle": title,
            "contentDigest": digest,
            "includesTitle": False,
            "audioCodec": "opus",
            "sampleRate": 48000,
            "warnCount": 0,
            "segments": segments,
        },
    )
    env.pack_store.upsert_job_and_chapters(
        f"job_{book_hash[:10]}",
        book_hash,
        book_url,
        [
            {
                "contentDigest": digest,
                "chapterIndex": index,
                "chapterTitle": title,
            }
        ],
        "换声联动测试书",
    )
    env.pack_store.mark_chapter_ready(book_hash, digest, 1)
    return digest


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://studio.test",
    )


async def _wait_task(manager: Any, task_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    record: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        record = manager.get_task(task_id)
        if record is not None and record["status"] in TERMINAL_STATUSES:
            return record
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} did not finish: {record}")


def test_t9_regen_all_is_atomic_and_online_install_loads_then_locks(
    tmp_path: Path,
) -> None:
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        studio_token="",
        chapter_title_announce=False,
        max_quality_retries=0,
        asr_check_mode="off",
        voice_registry_urls=[REGISTRY_URL],
    )
    app = create_app(
        config=config,
        provider=_FakeProvider(),
        start_worker=False,
        desktop_secret=DESKTOP_SECRET,
        config_path=tmp_path / "config.yaml",
    )
    env = SimpleNamespace(
        app=app,
        config=config,
        pack_store=app.state.pack_store,
        cast_store=app.state.cast_store,
        voice_store=app.state.voice_store,
        worker=app.state.worker,
        manager=app.state.task_manager,
        headers={"X-Desktop-Secret": DESKTOP_SECRET},
    )
    env.voice_store.save_catalog(
        [
            {
                "voice_id": "local_f_old",
                "name": "旧音色·温柔女声",
                "description": "温柔女声",
                "voice_type": "personal",
                "gender": "F",
                "ageGroup": "adult",
            }
        ]
    )
    online = _registry_entry(
        "reg_f_online",
        gender="F",
        name="在线·清冷师姐",
        persona=["清冷"],
        timbre=["清脆"],
        genres=["古风"],
    )
    online_narrator = _registry_entry(
        "reg_narrator_online",
        gender="M",
        name="旁白·在线纪实沉稳",
        persona=["沉稳"],
        timbre=["磁性"],
        genres=["悬疑"],
    )
    online_narrator["is_narrator"] = True
    online_narrator["category"] = "narrator"
    fake_registry = _FakeRegistry(
        [online, online_narrator],
        env.voice_store,
        failing={"reg_f_online"},
    )
    fake_reloader = _FakeReloader()
    app.state.registry_store = fake_registry
    app.state.engine_reloader = fake_reloader
    env.worker.registry_store = fake_registry
    env.worker.engine_reloader = fake_reloader

    book_hash = hashlib.md5(b"local://t9-regen-atomic").hexdigest()
    digest = _seed_ready_chapter(
        env,
        book_hash,
        title="第一章 换声",
        index=0,
        segments=[
            _manifest_segment(
                "seg_000",
                speaker="林清",
                voice_id="voice_old",
                text="林清低声说道，今夜的风比往常更冷一些。",
            ),
            _manifest_segment(
                "seg_001",
                speaker="林清",
                voice_id="voice_old",
                text="林清把窗子轻轻关好，转身看向屋内的众人。",
            ),
        ],
    )
    env.cast_store.save_cast(
        book_hash,
        [
            {
                "name": "林清",
                "gender": "F",
                "ageGroup": "adult",
                "persona": "清冷",
                "voice_id": "voice_old",
                "voiceName": "旧音色",
                "lockedByUser": False,
                "aliases": [],
                "lineCount": 2,
            }
        ],
    )
    regen_calls: list[str] = []

    async def fake_regenerate(**kwargs: Any) -> dict[str, Any]:
        regen_calls.append(str(kwargs.get("segment_id") or ""))
        return {"packVersion": 2, "segmentId": kwargs.get("segment_id")}

    env.worker.regenerate_segment = fake_regenerate  # type: ignore[method-assign]

    async def scenario() -> None:
        async with _client(app) as client:
            # Recommendations expose both the local installed voice and the
            # uninstalled online candidate with the new fields.
            recommendations = await client.get(
                f"/api/desktop/books/{book_hash}/cast/"
                f"{quote('林清', safe='')}/recommendations",
                headers=env.headers,
                params={"content_digest": digest, "include_registry": "true"},
            )
            assert recommendations.status_code == 200, recommendations.text
            items = {
                item["voice_id"]: item
                for item in recommendations.json()["recommendations"]
            }
            online_item = items["reg_f_online"]
            assert online_item["installed"] is False
            assert online_item["sampleUrl"] == (
                "/api/desktop/registry/voices/reg_f_online/sample"
            )
            assert online_item["timbreTags"] == ["清脆"]
            assert online_item["personaTags"] == ["清冷"]
            assert online_item["genres"] == ["古风"]
            assert online_item["packName"] == "xianxia_cast"
            assert online_item["gender"] == "F"
            assert online_item["age"] == "adult"
            local_item = items["local_f_old"]
            assert local_item["installed"] is True
            assert local_item["sampleUrl"] == (
                "/api/desktop/voices/local_f_old/sample"
            )

            narrator = await client.get(
                f"/api/desktop/books/{book_hash}/cast/"
                f"{quote('旁白', safe='')}/recommendations",
                headers=env.headers,
                params={"content_digest": digest, "include_registry": "true"},
            )
            assert narrator.status_code == 200, narrator.text
            narrator_items = {
                item["voice_id"]: item
                for item in narrator.json()["recommendations"]
            }
            assert "reg_narrator_online" in narrator_items
            narrator_item = narrator_items["reg_narrator_online"]
            assert narrator_item["installed"] is False
            assert narrator_item["sampleUrl"] == (
                "/api/desktop/registry/voices/reg_narrator_online/sample"
            )
            assert narrator_item["gender"] == "M"
            assert narrator_item["timbreTags"] == ["磁性"]

            # 1. Failed install: task fails and the cast is untouched.
            failed = await client.post(
                f"/api/desktop/books/{book_hash}/cast/"
                f"{quote('林清', safe='')}/regen-all",
                headers=env.headers,
                json={
                    "voiceId": "reg_f_online",
                    "scope": "chapter",
                    "contentDigest": digest,
                    "lockCast": True,
                },
            )
            assert failed.status_code == 200, failed.text
            failed_record = await _wait_task(
                env.manager, failed.json()["task_id"]
            )
            assert failed_record["status"] == "failed", failed_record
            cast_entry = next(
                entry
                for entry in env.cast_store.load_cast(book_hash)
                if entry.name == "林清"
            )
            assert cast_entry.voice_id == "voice_old"
            assert cast_entry.lockedByUser is False
            assert regen_calls == []

            # 2. Successful install: download -> waited reload -> lock -> regen.
            fake_registry.failing.clear()
            completed = await client.post(
                f"/api/desktop/books/{book_hash}/cast/"
                f"{quote('林清', safe='')}/regen-all",
                headers=env.headers,
                json={
                    "voiceId": "reg_f_online",
                    "scope": "chapter",
                    "contentDigest": digest,
                    "lockCast": True,
                },
            )
            assert completed.status_code == 200, completed.text
            done_record = await _wait_task(
                env.manager, completed.json()["task_id"]
            )
            assert done_record["status"] == "completed", done_record
            assert done_record["result"]["regenerated"] == 2

    _run(scenario())

    assert fake_registry.install_calls == [
        ["reg_f_online"],
        ["reg_f_online"],
    ]
    assert len(fake_reloader.calls) == 1
    assert fake_reloader.calls[0]["wait_ready"] is True
    assert fake_reloader.calls[0]["expected_voice_ids"] == ["reg_f_online"]
    assert regen_calls == ["seg_000", "seg_001"]
    cast_entry = next(
        entry
        for entry in env.cast_store.load_cast(book_hash)
        if entry.name == "林清"
    )
    assert cast_entry.voice_id == "reg_f_online"
    assert cast_entry.voiceName == "在线·清冷师姐"
    assert cast_entry.lockedByUser is True
