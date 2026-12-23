"""Tests for per-book narrator persistence, universal cast lock API, and worker binding."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from app.config import StudioConfig
from app.main import create_app
from app.pipeline import worker as worker_module
from app.pipeline.audio_post import SAMPLE_RATE
from app.pipeline.splitter import compute_content_digest
from app.schemas import NarratorBinding
from app.store.cast_store import CastStore

DESKTOP_SECRET = "desk-secret"
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _run(coro, timeout: float = 60.0):
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))


def _fake_pcm(text: str, seed: int = 0) -> bytes:
    duration_ms = max(600.0, len(text or "") * 220.0)
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    value = 1500 + (int(seed or 0) % 13) * 71
    return value.to_bytes(2, "little", signed=True) * frames


class _MockProvider:
    provider_name = "fake"

    async def health(self) -> dict[str, Any]:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict[str, Any]]:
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
        return _fake_pcm(text, int(seed or 0))


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://studio.test",
    )


async def _wait_task(manager, task_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    record: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        record = manager.get_task(task_id)
        if record is not None and record["status"] in TERMINAL_STATUSES:
            return record
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} did not finish: {record}")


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

    monkeypatch.setattr(
        worker_module, "postprocess_pcm_to_opus", fake_postprocess
    )
    monkeypatch.setattr(worker_module, "decode_audio_to_pcm", fake_decode)


def _make_env(tmp_path: Path) -> SimpleNamespace:
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        studio_token="",
        max_segment_chars=150,
        tts_parallel_slots=1,
        chapter_title_announce=False,
        max_quality_retries=0,
        asr_check_mode="off",
    )
    provider = _MockProvider()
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
        manager=app.state.task_manager,
        worker=app.state.worker,
    )


def _seed_catalog(env: SimpleNamespace) -> None:
    env.voice_store.save_voice_metadata(
        "voc_narrator_archived",
        "沉稳书生旁白",
        description="归档旁白音色",
        voice_type="preset",
        gender="M",
        age="adult",
        is_narrator=True,
        archived=True,
    )
    env.voice_store.save_voice_metadata(
        "voice_narr_new",
        "旁白·温厚男声",
        description="新旁白音色",
        voice_type="preset",
        gender="M",
        age="adult",
        is_narrator=True,
        archived=False,
    )
    env.voice_store.save_voice_metadata(
        "voice_hero",
        "少年·清朗阳光",
        description="主角音色",
        voice_type="preset",
        gender="M",
        age="youth",
        is_narrator=False,
        archived=False,
    )
    env.voice_store.save_voice_metadata(
        "voice_extra_new",
        "路人·干练男声",
        description="临演新音色",
        voice_type="preset",
        gender="M",
        age="adult",
        is_narrator=False,
        archived=False,
    )


def _seed_chapter(
    env: SimpleNamespace,
    book_hash: str,
    digest: str,
    *,
    title: str = "第一章",
    index: int = 0,
    segments: list[dict[str, Any]],
) -> None:
    store = env.pack_store
    book_url = f"https://example.com/book/{book_hash}"
    chapter_url = f"https://example.com/ch/{index}"
    store.save_source(
        book_hash,
        digest,
        {
            "schemaVersion": 2,
            "bookUrl": book_url,
            "bookTitle": "测试书",
            "bookHash": book_hash,
            "chapterUrl": chapter_url,
            "chapterIndex": index,
            "chapterTitle": title,
            "paragraphs": [seg.get("text", "") for seg in segments],
            "contentDigest": digest,
            "includesTitle": False,
        },
    )
    store.save_manifest_atomic(
        book_hash,
        digest,
        {
            "schemaVersion": 2,
            "packVersion": 1,
            "bookUrl": book_url,
            "bookHash": book_hash,
            "chapterUrl": chapter_url,
            "chapterIndex": index,
            "chapterTitle": title,
            "contentDigest": digest,
            "segments": segments,
        },
    )
    for seg in segments:
        store.write_segment(
            book_hash, digest, seg["segmentId"], b"OggS" + b"\x00" * 32
        )
    store.upsert_job_and_chapters(
        f"job_{book_hash[:8]}_{digest[:8]}",
        book_hash,
        book_url,
        [
            {
                "contentDigest": digest,
                "chapterIndex": index,
                "chapterTitle": title,
            }
        ],
        "测试书",
    )
    store.mark_chapter_ready(book_hash, digest, 1)


# ---------------------------------------------------------------------------
# 1. CastStore narrator persistence
# ---------------------------------------------------------------------------
def test_cast_store_narrator_persistence_and_reset(tmp_path: Path) -> None:
    store = CastStore(tmp_path / "data")
    book_hash = hashlib.md5(b"https://example.com/narrator-store").hexdigest()

    with pytest.raises(ValueError):
        store.load_narrator("../bad")

    assert store.load_narrator(book_hash) is None

    saved = store.save_narrator(
        book_hash,
        {
            "voiceId": "voice_narr_new",
            "voice_name": "旁白·温厚男声",
            "locked_by_user": True,
        },
        valid_voice_ids={"voice_narr_new"},
    )
    assert saved is not None
    assert saved.voice_id == "voice_narr_new"
    assert saved.voiceName == "旁白·温厚男声"
    assert saved.lockedByUser is True

    # book_{hash}.json must remain untouched (list[CastEntry], no 旁白).
    store.save_cast(book_hash, [{"name": "林清", "voice_id": "voice_hero"}])
    raw_cast = json.loads(store.cast_path(book_hash).read_text(encoding="utf-8"))
    assert isinstance(raw_cast, list)
    assert [row["name"] for row in raw_cast] == ["林清"]

    # Locked narrator survives reset_unlocked_narrator.
    kept = store.reset_unlocked_narrator(book_hash)
    assert kept is not None
    assert kept.lockedByUser is True
    assert kept.voice_id == "voice_narr_new"

    # Unlocked narrator is cleared by reset_unlocked_narrator.
    store.save_narrator(
        book_hash,
        NarratorBinding(
            voice_id="voice_narr_new",
            voiceName="旁白·温厚男声",
            lockedByUser=False,
        ),
    )
    assert store.reset_unlocked_narrator(book_hash) is None
    assert store.load_narrator(book_hash) is None


# ---------------------------------------------------------------------------
# 2. Studio cast routes: narrator round-trip, inference & legacy compat
# ---------------------------------------------------------------------------
def test_studio_cast_routes_narrator_round_trip_and_inference(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    _seed_catalog(env)
    book_hash = hashlib.md5(b"https://example.com/studio-cast-narrator").hexdigest()
    digest = compute_content_digest(["夜色降临。"], "第一章")[0]
    _seed_chapter(
        env,
        book_hash,
        digest,
        segments=[
            {
                "segmentId": "seg_000",
                "speaker": "旁白",
                "isDialogue": False,
                "voiceId": "voc_narrator_archived",
                "voiceName": "voc_narrator_archived",
                "text": "夜色降临。",
            }
        ],
    )

    async def scenario() -> None:
        async with _client(env.app) as client:
            # 1. GET infers narrator from manifest and resolves archived Chinese name.
            get_res = await client.get(f"/api/studio/books/{book_hash}/cast")
            assert get_res.status_code == 200, get_res.text
            body = get_res.json()
            assert body["narrator"]["voice_id"] == "voc_narrator_archived"
            assert body["narrator"]["voiceName"] == "沉稳书生旁白"
            assert body["narrator"]["lockedByUser"] is False

            # 2. Legacy PUT without narrator field keeps existing behavior.
            legacy_put = await client.put(
                f"/api/studio/books/{book_hash}/cast",
                json={
                    "bookHash": book_hash,
                    "cast": [
                        {
                            "name": "林清",
                            "voice_id": "voice_hero",
                            "voiceName": "少年·清朗阳光",
                            "lockedByUser": False,
                        }
                    ],
                },
            )
            assert legacy_put.status_code == 200, legacy_put.text

            # 3. PUT with narrator persists lock and voice.
            put_res = await client.put(
                f"/api/studio/books/{book_hash}/cast",
                json={
                    "bookHash": book_hash,
                    "cast": legacy_put.json()["cast"],
                    "narrator": {
                        "voice_id": "voice_narr_new",
                        "voiceName": "旁白·温厚男声",
                        "lockedByUser": True,
                    },
                },
            )
            assert put_res.status_code == 200, put_res.text
            assert put_res.json()["narrator"]["lockedByUser"] is True
            assert put_res.json()["narrator"]["voice_id"] == "voice_narr_new"

            # 4. reset-unlocked clears unlocked cast but preserves locked narrator.
            reset_res = await client.post(
                f"/api/studio/books/{book_hash}/cast/reset-unlocked"
            )
            assert reset_res.status_code == 200, reset_res.text
            reset_body = reset_res.json()
            assert reset_body["cast"][0]["voice_id"] == ""
            assert reset_body["narrator"]["lockedByUser"] is True
            assert reset_body["narrator"]["voice_id"] == "voice_narr_new"

    _run(scenario())


# ---------------------------------------------------------------------------
# 3. PATCH /api/desktop/books/{book_hash}/cast/{character_name}/lock
# ---------------------------------------------------------------------------
def test_desktop_cast_lock_patch_narrator_cast_and_ephemeral(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    _seed_catalog(env)
    book_hash = hashlib.md5(b"https://example.com/lock-patch").hexdigest()
    digest = compute_content_digest(["旁白句", "路人句"], "第一章")[0]
    _seed_chapter(
        env,
        book_hash,
        digest,
        segments=[
            {
                "segmentId": "seg_000",
                "speaker": "旁白",
                "isDialogue": False,
                "voiceId": "voc_narrator_archived",
                "text": "旁白句",
            },
            {
                "segmentId": "seg_001",
                "speaker": "路人甲",
                "isDialogue": True,
                "voiceId": "voice_extra_new",
                "text": "路人句",
            },
        ],
    )
    env.cast_store.save_cast(
        book_hash,
        [{"name": "陈默", "voice_id": "voice_hero", "lockedByUser": False}],
    )

    async def scenario() -> None:
        async with _client(env.app) as client:
            # Invalid payload
            bad = await client.patch(
                f"/api/desktop/books/{book_hash}/cast/{quote('旁白', safe='')}/lock",
                headers=env.headers,
                json={"locked": "yes"},
            )
            assert bad.status_code == 400

            # Narrator lock (inferred from manifest + archived name resolved)
            narr_lock = await client.patch(
                f"/api/desktop/books/{book_hash}/cast/{quote('旁白', safe='')}/lock",
                headers=env.headers,
                json={"locked": True, "contentDigest": digest},
            )
            assert narr_lock.status_code == 200, narr_lock.text
            narr_char = narr_lock.json()["character"]
            assert narr_char["isNarrator"] is True
            assert narr_char["lockedByUser"] is True
            assert narr_char["voice_id"] == "voc_narrator_archived"
            assert narr_char["voiceName"] == "沉稳书生旁白"

            # Narrator unlock
            narr_unlock = await client.patch(
                f"/api/desktop/books/{book_hash}/cast/{quote('旁白', safe='')}/lock",
                headers=env.headers,
                json={"locked": False},
            )
            assert narr_unlock.status_code == 200
            assert narr_unlock.json()["character"]["lockedByUser"] is False

            # Existing cast lock
            role_lock = await client.patch(
                f"/api/desktop/books/{book_hash}/cast/{quote('陈默', safe='')}/lock",
                headers=env.headers,
                json={"locked": True},
            )
            assert role_lock.status_code == 200
            assert role_lock.json()["character"]["lockedByUser"] is True
            assert role_lock.json()["character"]["voiceName"] == "少年·清朗阳光"

            # Ephemeral unlock does not add to cast
            eph_unlock = await client.patch(
                f"/api/desktop/books/{book_hash}/cast/{quote('路人甲', safe='')}/lock",
                headers=env.headers,
                json={"locked": False, "contentDigest": digest},
            )
            assert eph_unlock.status_code == 200
            assert eph_unlock.json()["character"]["isEphemeral"] is True
            assert all(
                e.name != "路人甲" for e in env.cast_store.load_cast(book_hash)
            )

            # Ephemeral lock promotes character into cast
            eph_lock = await client.patch(
                f"/api/desktop/books/{book_hash}/cast/{quote('路人甲', safe='')}/lock",
                headers=env.headers,
                json={"locked": True, "contentDigest": digest},
            )
            assert eph_lock.status_code == 200, eph_lock.text
            assert eph_lock.json()["character"]["isEphemeral"] is False
            assert eph_lock.json()["character"]["lockedByUser"] is True
            assert any(
                e.name == "路人甲" and e.lockedByUser
                for e in env.cast_store.load_cast(book_hash)
            )

            # Locking unknown character with no voice returns 400
            no_voice = await client.patch(
                f"/api/desktop/books/{book_hash}/cast/{quote('无名氏', safe='')}/lock",
                headers=env.headers,
                json={"locked": True},
            )
            assert no_voice.status_code == 400

    _run(scenario())


# ---------------------------------------------------------------------------
# 4. regen-all lockCast behavior for narrator/ephemeral + recommendations
# ---------------------------------------------------------------------------
def test_regen_all_lock_cast_and_recommendations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    env = _make_env(tmp_path)
    _seed_catalog(env)
    book_hash = hashlib.md5(b"https://example.com/regen-lock").hexdigest()
    digest = compute_content_digest(["旁白", "路人乙"], "第一章")[0]
    _seed_chapter(
        env,
        book_hash,
        digest,
        segments=[
            {
                "segmentId": "seg_000",
                "speaker": "旁白",
                "isDialogue": False,
                "voiceId": "voc_narrator_archived",
                "text": "旁白",
            },
            {
                "segmentId": "seg_001",
                "speaker": "路人乙",
                "isDialogue": True,
                "voiceId": "voice_hero",
                "text": "路人乙",
            },
        ],
    )

    async def scenario() -> None:
        async with _client(env.app) as client:
            # 1. regen-all narrator with lockCast=True persists narrator lock
            r1 = await client.post(
                f"/api/desktop/books/{book_hash}/cast/{quote('旁白', safe='')}/regen-all",
                headers=env.headers,
                json={
                    "voiceId": "voice_narr_new",
                    "scope": "chapter",
                    "contentDigest": digest,
                    "lockCast": True,
                },
            )
            assert r1.status_code == 200, r1.text
            rec1 = await _wait_task(env.manager, r1.json()["task_id"])
            assert rec1["status"] == "completed", rec1

            narr = env.cast_store.load_narrator(book_hash)
            assert narr is not None
            assert narr.voice_id == "voice_narr_new"
            assert narr.voiceName == "旁白·温厚男声"
            assert narr.lockedByUser is True

            # Recommendations reflects narrator lock state & Chinese name
            recs = await client.get(
                f"/api/desktop/books/{book_hash}/cast/{quote('旁白', safe='')}/recommendations",
                headers=env.headers,
                params={"content_digest": digest},
            )
            assert recs.status_code == 200, recs.text
            char = recs.json()["character"]
            assert char["lockedByUser"] is True
            assert char["voice_id"] == "voice_narr_new"
            assert char["voiceName"] == "旁白·温厚男声"

            # 2. regen-all ephemeral with lockCast=False does NOT promote/lock
            r2 = await client.post(
                f"/api/desktop/books/{book_hash}/cast/{quote('路人乙', safe='')}/regen-all",
                headers=env.headers,
                json={
                    "voiceId": "voice_extra_new",
                    "scope": "chapter",
                    "contentDigest": digest,
                    "lockCast": False,
                },
            )
            assert r2.status_code == 200, r2.text
            rec2 = await _wait_task(env.manager, r2.json()["task_id"])
            assert rec2["status"] == "completed", rec2
            assert all(
                e.name != "路人乙" for e in env.cast_store.load_cast(book_hash)
            )

            # 3. regen-all ephemeral with lockCast=True promotes & locks
            r3 = await client.post(
                f"/api/desktop/books/{book_hash}/cast/{quote('路人乙', safe='')}/regen-all",
                headers=env.headers,
                json={
                    "voiceId": "voice_extra_new",
                    "scope": "chapter",
                    "contentDigest": digest,
                    "lockCast": True,
                },
            )
            assert r3.status_code == 200, r3.text
            rec3 = await _wait_task(env.manager, r3.json()["task_id"])
            assert rec3["status"] == "completed", rec3
            promoted = next(
                (e for e in env.cast_store.load_cast(book_hash) if e.name == "路人乙"),
                None,
            )
            assert promoted is not None
            assert promoted.lockedByUser is True
            assert promoted.voice_id == "voice_extra_new"

    _run(scenario())


# ---------------------------------------------------------------------------
# 5. StudioWorker honors locked per-book narrator over incoming global narrator
# ---------------------------------------------------------------------------
def test_worker_planning_uses_locked_book_narrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _make_env(tmp_path)
    _seed_catalog(env)
    book_hash = hashlib.md5(b"https://example.com/worker-narrator").hexdigest()
    env.cast_store.save_narrator(
        book_hash,
        NarratorBinding(
            voice_id="voice_narr_new",
            voiceName="旁白·温厚男声",
            lockedByUser=True,
        ),
    )

    captured: dict[str, Any] = {}

    class _FakeDirector:
        last_director_mode = "rule_only"
        last_alias_merges: tuple[tuple[str, str], ...] = ()

        def __init__(self, _config) -> None:
            pass

        async def direct_chapter(self, **kwargs):
            captured["direct_narrator_id"] = kwargs["narrator_voice_id"]
            captured["direct_narrator_name"] = kwargs["narrator_voice_name"]
            return (
                [
                    {
                        "paragraph_index": 0,
                        "text": "夜色降临。",
                        "speaker": "旁白",
                        "is_dialogue": False,
                        "voice_id": kwargs["narrator_voice_id"],
                        "voice_name": kwargs["narrator_voice_name"],
                    }
                ],
                [],
            )

    def fake_split(spans, **kwargs):
        captured["split_narrator_id"] = kwargs["narrator_voice_id"]
        captured["split_narrator_name"] = kwargs["narrator_voice_name"]
        return []

    monkeypatch.setattr(worker_module, "ChapterDirector", _FakeDirector)
    monkeypatch.setattr(worker_module, "split_directed_spans", fake_split)

    source = {
        "bookHash": book_hash,
        "bookUrl": "https://example.com/worker-narrator",
        "chapterUrl": "https://example.com/worker-narrator/1",
        "chapterIndex": 1,
        "chapterTitle": "第二章",
        "contentDigest": "a" * 32,
        "paragraphs": ["夜色降临。"],
        "narratorVoiceId": "voc_narrator_archived",
        "narratorVoiceName": "旧旁白",
    }

    _run(env.worker._build_plan(source))

    assert captured["direct_narrator_id"] == "voice_narr_new"
    assert captured["direct_narrator_name"] == "旁白·温厚男声"
    assert captured["split_narrator_id"] == "voice_narr_new"
    assert captured["split_narrator_name"] == "旁白·温厚男声"
