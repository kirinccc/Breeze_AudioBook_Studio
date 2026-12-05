"""Batch 3.2 V3 cast-swap API tests (T8, T9) and tempo consistency.

Every TTS call is mocked and no FFmpeg / GPU / running ``breeze-server`` is
required: the worker's codec helpers are stubbed for the async regen tests.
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

import app.desktop_api as desktop_api
from app.config import StudioConfig
from app.main import create_app
from app.pipeline import worker as worker_module
from app.pipeline.audio_post import SAMPLE_RATE

DESKTOP_SECRET = "desk-secret"
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _run(coro, timeout: float = 60.0):
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))


def _fake_pcm(text: str, seed: int = 0) -> bytes:
    """Deterministic s16le PCM sized to the spoken text."""
    duration_ms = max(600.0, len(text or "") * 220.0)
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    value = 1500 + (int(seed or 0) % 13) * 71
    return value.to_bytes(2, "little", signed=True) * frames


class _MockProvider:
    """Minimal hermetic TTS provider used by every request in this suite."""

    provider_name = "fake"

    def __init__(self) -> None:
        self.synth_calls: list[dict[str, Any]] = []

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
        self.synth_calls.append(
            {"text": text, "voice_id": voice_id, "seed": seed}
        )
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
    """Replace the worker codec with deterministic in-memory containers."""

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


def _make_env(tmp_path: Path, *, output_tempo: float = 1.08) -> SimpleNamespace:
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
        output_tempo=output_tempo,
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
        worker=app.state.worker,
        manager=app.state.task_manager,
    )


def _segment(
    segment_id: str,
    *,
    speaker: str,
    voice_id: str,
    text: str,
    voice_name: str = "",
    emotion: str = "",
    is_dialogue: bool = True,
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
        "isDialogue": is_dialogue,
        "speaker": speaker,
        "voiceId": voice_id,
        "voiceName": voice_name or voice_id,
        "emotion": emotion,
        "vocalTag": "",
        "seed": 42,
        "audioFile": f"{segment_id}.opus",
        "durationMs": 500,
        "pauseAfterMs": 0,
        "qualityFlag": "ok",
        "qualityNote": "",
    }


def _seed_chapter(
    env: SimpleNamespace,
    book_hash: str,
    content_digest: str,
    *,
    title: str,
    index: int,
    segments: list[dict[str, Any]],
    status: str = "ready",
) -> None:
    """Write source + manifest + audio and register the chapter row."""
    store = env.pack_store
    book_url = f"local://{book_hash}"
    store.save_source(
        book_hash,
        content_digest,
        {
            "schemaVersion": 2,
            "bookUrl": book_url,
            "bookTitle": "换声测试书",
            "bookHash": book_hash,
            "chapterUrl": f"{book_url}#ch-{index}",
            "chapterIndex": index,
            "chapterTitle": title,
            "paragraphs": [segment["text"] for segment in segments],
            "contentDigest": content_digest,
            "includesTitle": False,
        },
    )
    for segment in segments:
        store.write_segment(
            book_hash, content_digest, segment["segmentId"], b"OggS-old"
        )
    store.save_manifest_atomic(
        book_hash,
        content_digest,
        {
            "schemaVersion": 2,
            "packVersion": 1,
            "bookUrl": book_url,
            "bookHash": book_hash,
            "chapterUrl": f"{book_url}#ch-{index}",
            "chapterIndex": index,
            "chapterTitle": title,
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
                "chapterIndex": index,
                "chapterTitle": title,
            }
        ],
        "换声测试书",
    )
    if status == "ready":
        store.mark_chapter_ready(book_hash, content_digest, 1)


def _digest(paragraphs: list[str], title: str) -> str:
    # A stable 32-char hex digest is enough for the pack store.
    raw = ("\n".join(paragraphs) + "|" + title).encode("utf-8")
    return hashlib.md5(raw).hexdigest()


def _seed_v3_catalog(env: SimpleNamespace) -> None:
    env.voice_store.save_catalog(
        [
            {
                "voice_id": "voice_best",
                "name": "清冷女声",
                "description": "清冷而清脆的女声",
                "voice_type": "personal",
                "gender": "F",
                "ageGroup": "adult",
                "tags": [],
                "persona_tags": ["清冷"],
                "timbre_tags": ["清脆"],
                "genres": ["古风"],
            },
            {
                "voice_id": "voice_alt",
                "name": "温婉女声",
                "description": "温婉的女声",
                "voice_type": "personal",
                "gender": "F",
                "ageGroup": "adult",
                "tags": [],
                "persona_tags": ["温婉"],
                "timbre_tags": ["圆润"],
                "genres": ["都市"],
            },
            {
                "voice_id": "voice_used",
                "name": "凌厉女声",
                "description": "凌厉的女声",
                "voice_type": "personal",
                "gender": "F",
                "ageGroup": "adult",
                "tags": [],
                "persona_tags": ["凌厉"],
                "timbre_tags": ["磁性"],
                "genres": ["悬疑"],
            },
            {
                "voice_id": "voice_narr",
                "name": "旁白·沉稳男声",
                "description": "沉稳的旁白男声",
                "voice_type": "personal",
                "gender": "M",
                "ageGroup": "adult",
                "tags": [],
                "is_narrator": True,
            },
            {
                "voice_id": "voice_narr_alt",
                "name": "旁白·温柔女声",
                "description": "温柔的旁白女声",
                "voice_type": "personal",
                "gender": "F",
                "ageGroup": "adult",
                "tags": [],
                "is_narrator": True,
            },
        ]
    )


# The cast-swap fixture shared by T8 and T9.
TEXT_TARGET = "清儿低声说道，今夜的风比往常更冷一些。"  # 12-45 chars
TEXT_SECOND = "林清把窗子轻轻关好，转身看向屋内的众人。"  # 12-45 chars
TEXT_EPHEMERAL = "我只是恰好路过此地的一名普通路人。"
TEXT_NARRATOR = "夜色渐深，庭院里只剩下一盏孤灯。"


def _seed_cast_swap_book(env: SimpleNamespace) -> SimpleNamespace:
    book_hash = hashlib.md5(b"local://v3-cast-swap").hexdigest()
    digest_a = _digest(["章节A"], "第一章 风起")
    digest_b = _digest(["章节B"], "第二章 夜行")
    segments_a = [
        _segment("seg_000", speaker="林清", voice_id="voice_old", text="好。"),
        _segment(
            "seg_001",
            speaker="清儿",
            voice_id="voice_old",
            text=TEXT_TARGET,
            voice_name="旧音色",
        ),
        _segment(
            "seg_002",
            speaker="林清",
            voice_id="voice_old",
            text=TEXT_SECOND,
            voice_name="旧音色",
        ),
        _segment(
            "seg_003",
            speaker="沈墨",
            voice_id="voice_used",
            text="沈墨冷冷地扫了一眼门口。",
            voice_name="凌厉女声",
        ),
        _segment(
            "seg_004",
            speaker="路人甲",
            voice_id="voice_extra",
            text=TEXT_EPHEMERAL,
            voice_name="临时龙套音色",
        ),
        _segment(
            "seg_005",
            speaker="旁白",
            voice_id="voice_narr",
            text=TEXT_NARRATOR,
            voice_name="旁白·沉稳男声",
            is_dialogue=False,
        ),
    ]
    segments_b = [
        _segment(
            "seg_000",
            speaker="林清",
            voice_id="voice_old",
            text="章B中的林清仍然使用旧音色。",
            voice_name="旧音色",
        ),
        _segment(
            "seg_001",
            speaker="清儿",
            voice_id="voice_old",
            text="章B中的清儿同样保持旧音色。",
            voice_name="旧音色",
        ),
        _segment(
            "seg_002",
            speaker="沈墨",
            voice_id="voice_used",
            text="章B中沈墨也在场。",
            voice_name="凌厉女声",
        ),
    ]
    _seed_chapter(
        env,
        book_hash,
        digest_a,
        title="第一章 风起",
        index=0,
        segments=segments_a,
    )
    _seed_chapter(
        env,
        book_hash,
        digest_b,
        title="第二章 夜行",
        index=1,
        segments=segments_b,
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
                "aliases": ["清儿"],
                "personaTags": ["清冷"],
                "timbreTags": ["清脆"],
                "lineCount": 8,
            },
            {
                "name": "沈墨",
                "gender": "F",
                "ageGroup": "adult",
                "persona": "凌厉",
                "voice_id": "voice_used",
                "voiceName": "凌厉女声",
                "aliases": [],
                "lineCount": 4,
            },
        ],
    )
    return SimpleNamespace(
        book_hash=book_hash,
        digest_a=digest_a,
        digest_b=digest_b,
        segments_a=segments_a,
        segments_b=segments_b,
    )


# ---------------------------------------------------------------------------
# T8: cast recommendations, ephemeral roles, narrator pool and sample-line
# ---------------------------------------------------------------------------
def test_t8_cast_recommendations_ephemeral_narrator_and_sample_line(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    _seed_v3_catalog(env)
    book = _seed_cast_swap_book(env)

    async def scenario() -> None:
        async with _client(env.app) as client:
            # 1. Normal cast character ------------------------------------
            response = await client.get(
                f"/api/desktop/books/{book.book_hash}/cast/"
                f"{quote('林清', safe='')}/recommendations",
                headers=env.headers,
                params={"content_digest": book.digest_a, "limit": 6},
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["bookHash"] == book.book_hash
            character = body["character"]
            assert character["name"] == "林清"
            assert character["voice_id"] == "voice_old"
            assert character["isEphemeral"] is False
            assert character["isNarrator"] is False
            assert character["timbreTags"] == ["清脆"]
            assert character["personaTags"] == ["清冷"]

            sample_lines = body["sampleLines"]
            assert sample_lines
            assert all(
                set(line) == {"segmentId", "text", "emotion"}
                for line in sample_lines
            )
            # Prefers 12-45 char dialogue from the requested chapter.
            assert sample_lines[0]["text"] == TEXT_TARGET
            assert 12 <= len(sample_lines[0]["text"]) <= 45
            assert sample_lines[0]["segmentId"] == "seg_001"

            used = body["chapterUsedVoices"]
            assert "voice_used" in used
            assert "沈墨" in used["voice_used"]

            recommendations = body["recommendations"]
            assert recommendations
            assert all(
                set(item)
                == {"voice_id", "name", "score", "reasons", "occupiedBy"}
                for item in recommendations
            )
            scores = [item["score"] for item in recommendations]
            assert scores == sorted(scores, reverse=True)
            # The voice already used in this chapter is pushed to the end
            # and names the character occupying it.
            assert recommendations[-1]["voice_id"] == "voice_used"
            assert "沈墨" in recommendations[-1]["occupiedBy"]
            assert "同章音色已被占用" in " ".join(
                recommendations[-1]["reasons"]
            )
            assert any(
                item["voice_id"] == "voice_best" for item in recommendations
            )

            # 2. Ephemeral role only present in the chapter manifest ------
            ephemeral = await client.get(
                f"/api/desktop/books/{book.book_hash}/cast/"
                f"{quote('路人甲', safe='')}/recommendations",
                headers=env.headers,
                params={"content_digest": book.digest_a, "limit": 6},
            )
            assert ephemeral.status_code == 200, ephemeral.text
            ephemeral_body = ephemeral.json()
            ephemeral_character = ephemeral_body["character"]
            assert ephemeral_character["isEphemeral"] is True
            assert ephemeral_character["isNarrator"] is False
            assert ephemeral_character["voice_id"] == "voice_extra"
            assert ephemeral_character["voiceName"] == "临时龙套音色"
            assert ephemeral_body["sampleLines"][0]["text"] == TEXT_EPHEMERAL
            assert ephemeral_body["recommendations"]

            # 3. Narrator uses the is_narrator voice pool -----------------
            narrator = await client.get(
                f"/api/desktop/books/{book.book_hash}/cast/"
                f"{quote('旁白', safe='')}/recommendations",
                headers=env.headers,
                params={"content_digest": book.digest_a, "limit": 6},
            )
            assert narrator.status_code == 200, narrator.text
            narrator_body = narrator.json()
            narrator_character = narrator_body["character"]
            assert narrator_character["isNarrator"] is True
            assert narrator_character["isEphemeral"] is False
            assert narrator_character["voice_id"] == "voice_narr"
            narrator_ids = {
                item["voice_id"] for item in narrator_body["recommendations"]
            }
            assert narrator_ids == {"voice_narr", "voice_narr_alt"}
            assert "voice_best" not in narrator_ids
            assert narrator_body["sampleLines"][0]["text"] == TEXT_NARRATOR

            # 4. Legacy sample-line endpoint keeps its contract -----------
            legacy = await client.get(
                f"/api/desktop/books/{book.book_hash}/cast/"
                f"{quote('林清', safe='')}/sample-line",
                headers=env.headers,
            )
            assert legacy.status_code == 200, legacy.text
            legacy_body = legacy.json()
            assert set(legacy_body) == {"line", "contentDigest"}
            assert legacy_body["line"]
            assert legacy_body["contentDigest"] == book.digest_a

    _run(scenario())


# ---------------------------------------------------------------------------
# T9: chapter-scoped cast regen, lock, plan invalidation, legacy payload
# ---------------------------------------------------------------------------
def test_t9_chapter_regen_locks_cast_and_invalidates_pending_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    env = _make_env(tmp_path)
    _seed_v3_catalog(env)
    book = _seed_cast_swap_book(env)

    # One queued (not yet synthesised) chapter with a pre-director plan.
    queued_digest = _digest(["章节C"], "第三章 未合成")
    queued_segments = [
        _segment(
            "seg_000",
            speaker="林清",
            voice_id="voice_old",
            text="这一章还没有合成。",
        )
    ]
    _seed_chapter(
        env,
        book.book_hash,
        queued_digest,
        title="第三章 未合成",
        index=2,
        segments=queued_segments,
        status="pending",
    )
    plan_path = env.pack_store.save_plan(
        book.book_hash,
        queued_digest,
        {"schemaVersion": 2, "segments": queued_segments},
    )
    assert plan_path.is_file()

    manifest_a_before = env.pack_store.load_manifest(
        book.book_hash, book.digest_a
    )
    manifest_b_before = env.pack_store.load_manifest(
        book.book_hash, book.digest_b
    )
    version_a_before = int(manifest_a_before["packVersion"])
    version_b_before = int(manifest_b_before["packVersion"])

    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.post(
                f"/api/desktop/books/{book.book_hash}/cast/"
                f"{quote('林清', safe='')}/regen-all",
                headers=env.headers,
                json={
                    "voiceId": "voice_new",
                    "scope": "chapter",
                    "contentDigest": book.digest_a,
                    "lockCast": True,
                },
            )
            assert response.status_code == 200, response.text
            record = await _wait_task(env.manager, response.json()["task_id"])
            assert record["status"] == "completed", record
            result = record["result"]
            assert set(result["affectedSegments"]) == {"seg_000", "seg_001", "seg_002"}
            assert result["affectedDigests"] == [book.digest_a]
            assert result["packVersion"] > version_a_before

            # Chapter B is untouched by the chapter-scoped run.
            manifest_b_mid = env.pack_store.load_manifest(
                book.book_hash, book.digest_b
            )
            assert manifest_b_mid["packVersion"] == version_b_before
            assert all(
                segment["voiceId"] in {"voice_old", "voice_used"}
                for segment in manifest_b_mid["segments"]
            )
            assert not env.pack_store.plan_path(
                book.book_hash, queued_digest
            ).is_file()
            version_a_after = int(
                env.pack_store.load_manifest(
                    book.book_hash, book.digest_a
                )["packVersion"]
            )

            # 6. Legacy payload (contentDigests, no scope) stays compatible.
            legacy = await client.post(
                f"/api/desktop/books/{book.book_hash}/cast/"
                f"{quote('林清', safe='')}/regen-all",
                headers=env.headers,
                json={
                    "voiceId": "voice_new",
                    "contentDigests": [book.digest_b],
                },
            )
            assert legacy.status_code == 200, legacy.text
            legacy_record = await _wait_task(
                env.manager, legacy.json()["task_id"]
            )
            assert legacy_record["status"] == "completed", legacy_record
            legacy_result = legacy_record["result"]
            assert legacy_result["affectedDigests"] == [book.digest_b]
            assert set(legacy_result["affectedSegments"]) == {"seg_000", "seg_001"}
            # The legacy book-scoped call only touched the requested digest.
            assert int(
                env.pack_store.load_manifest(
                    book.book_hash, book.digest_a
                )["packVersion"]
            ) == version_a_after

    _run(scenario())

    # 1. Only chapter A (including aliases) was re-synthesised.
    manifest_a = env.pack_store.load_manifest(book.book_hash, book.digest_a)
    by_id_a = {segment["segmentId"]: segment for segment in manifest_a["segments"]}
    assert by_id_a["seg_000"]["voiceId"] == "voice_new"
    assert by_id_a["seg_001"]["voiceId"] == "voice_new"  # alias 清儿
    assert by_id_a["seg_002"]["voiceId"] == "voice_new"
    assert by_id_a["seg_003"]["voiceId"] == "voice_used"
    assert manifest_a["packVersion"] > version_a_before

    manifest_b = env.pack_store.load_manifest(book.book_hash, book.digest_b)
    by_id_b = {segment["segmentId"]: segment for segment in manifest_b["segments"]}
    assert by_id_b["seg_000"]["voiceId"] == "voice_new"
    assert by_id_b["seg_001"]["voiceId"] == "voice_new"
    assert by_id_b["seg_002"]["voiceId"] == "voice_used"
    assert manifest_b["packVersion"] > version_b_before

    # 3. Cast entry locked to the requested voice.
    entries = {
        entry.name: entry for entry in env.cast_store.load_cast(book.book_hash)
    }
    assert entries["林清"].voice_id == "voice_new"
    assert entries["林清"].lockedByUser is True

    # 4. Pending pre-director plan was invalidated.
    assert not env.pack_store.plan_path(
        book.book_hash, queued_digest
    ).is_file()


# ---------------------------------------------------------------------------
# Tempo consistency between audition and playground post-processing
# ---------------------------------------------------------------------------
def test_output_tempo_is_consistent_across_audition_and_playground(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _make_env(tmp_path, output_tempo=1.12)
    tempos: dict[str, list[float]] = {"audition": [], "playground": []}

    def fake_postprocess(
        pcm,
        sample_rate=SAMPLE_RATE,
        bitrate="40k",
        ffmpeg_bin="",
        compression_level=5,
        **_kwargs,
    ):
        tempos["audition"].append(float(_kwargs.get("tempo", 1.0)))
        return b"OggS" + pcm

    def fake_encode(
        pcm,
        *,
        fmt: str = "opus",
        sample_rate: int = SAMPLE_RATE,
        ffmpeg_bin: str = "",
        tempo: float = 1.0,
    ):
        tempos["playground"].append(float(tempo))
        return b"OggS" + pcm, "audio/ogg"

    monkeypatch.setattr(
        desktop_api, "postprocess_pcm_to_opus", fake_postprocess
    )
    monkeypatch.setattr(desktop_api, "encode_pcm_to_format", fake_encode)

    async def scenario() -> None:
        async with _client(env.app) as client:
            for apply_tempo in (True, False):
                audition = await client.post(
                    "/api/desktop/voices/audition-batch",
                    headers=env.headers,
                    json={
                        "voiceIds": ["voice_test"],
                        "text": "试听语速一致性测试。",
                        "applyTempo": apply_tempo,
                    },
                )
                assert audition.status_code == 200, audition.text
                playground = await client.post(
                    "/api/desktop/playground/synthesize",
                    headers=env.headers,
                    json={
                        "voiceId": "voice_test",
                        "text": "试听语速一致性测试。",
                        "format": "opus",
                        "applyTempo": apply_tempo,
                    },
                )
                assert playground.status_code == 200, playground.text

    _run(scenario())

    assert tempos["audition"] == pytest.approx([1.12, 1.0])
    assert tempos["playground"] == pytest.approx([1.12, 1.0])
    assert tempos["audition"] == pytest.approx(tempos["playground"])
