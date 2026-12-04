"""Phase 4 polish: rich export metadata plus graceful engine restart.

Every test is hermetic: an in-memory provider replaces the engine, while the
export tests use the real bundled FFmpeg to prove that cover art, chapter gaps
and metadata tags end up in a genuine MP3/M4B file.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.config import StudioConfig
from app.main import create_app
from app.pipeline.audio_post import SAMPLE_RATE, postprocess_pcm_to_opus
from app.pipeline.exporter import build_ffmetadata, export_book_audio
from app.pipeline.splitter import compute_content_digest

DESKTOP_SECRET = "phase4-secret"
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
    "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------
class _FakeProvider:
    provider_name = "fake"

    async def list_voices(self) -> list[dict]:
        return []

    async def synthesize_pcm(self, **_kwargs) -> bytes:  # pragma: no cover
        raise AssertionError("synthesis is not part of this test module")


class _FakeSupervisor:
    def __init__(self) -> None:
        self.restart_calls: list[bool] = []
        self.needs_restart_for_voices = False

    def restart(self, wait: bool = False) -> dict:
        self.restart_calls.append(bool(wait))
        return self.status()

    def status(self) -> dict:
        return {
            "state": "ready",
            "managed": True,
            "parallel_slots": 1,
            "needs_restart_for_voices": self.needs_restart_for_voices,
            "pid": 4242,
            "uptime_sec": 1.0,
            "last_error": "",
        }


@pytest.fixture()
def env(tmp_path: Path) -> SimpleNamespace:
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        port=8081,
        max_segment_chars=150,
        tts_parallel_slots=1,
        chapter_title_announce=False,
        max_quality_retries=0,
    )
    supervisor = _FakeSupervisor()
    app = create_app(
        config=config,
        provider=_FakeProvider(),
        start_worker=False,
        desktop_secret=DESKTOP_SECRET,
        supervisor=supervisor,
        config_path=tmp_path / "config.yaml",
    )
    return SimpleNamespace(
        tmp_path=tmp_path,
        app=app,
        supervisor=supervisor,
        pack_store=app.state.pack_store,
        worker=app.state.worker,
        headers={"X-Desktop-Secret": DESKTOP_SECRET},
    )


def _client(app) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://studio.test")


async def _wait_task(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    task_id: str,
    timeout: float = 60.0,
) -> dict:
    deadline = time.monotonic() + timeout
    record: dict | None = None
    while time.monotonic() < deadline:
        response = await client.get(f"/api/desktop/tasks/{task_id}", headers=headers)
        assert response.status_code == 200
        record = response.json()
        if record["status"] in TERMINAL_STATUSES:
            return record
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} did not finish: {record}")


def _segment(segment_id: str, duration_ms: int = 400) -> dict:
    return {
        "segmentId": segment_id,
        "paragraphIndex": 0,
        "segmentIndex": int(segment_id.rsplit("_", 1)[-1]),
        "isLastInParagraph": True,
        "charOffsetInParagraph": 0,
        "charLength": 6,
        "text": "测试内容。",
        "ttsText": "测试内容。",
        "isDialogue": False,
        "speaker": "旁白",
        "voiceId": "voice_narrator",
        "voiceName": "voice_narrator",
        "emotion": "",
        "vocalTag": "",
        "seed": 42,
        "audioFile": f"{segment_id}.opus",
        "durationMs": duration_ms,
        "pauseAfterMs": 0,
        "qualityFlag": "ok",
        "qualityNote": "",
    }


def _real_opus(duration_ms: int = 400) -> bytes:
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    pcm = (1200).to_bytes(2, "little", signed=True) * frames
    return postprocess_pcm_to_opus(pcm, SAMPLE_RATE, "24k", "")


def _seed_book(env: SimpleNamespace, name: str, chapters: int = 2) -> tuple[str, list[str]]:
    store = env.pack_store
    book_hash = hashlib.md5(f"local://{name}".encode()).hexdigest()
    book_url = f"local://{book_hash}"
    opus = _real_opus(400)
    digests: list[str] = []
    for index in range(chapters):
        chapter_title = f"第{index + 1}章"
        digest = compute_content_digest(
            [f"第{index + 1}章正文内容。"], chapter_title
        )[0]
        segment = _segment("seg_000", duration_ms=400)
        store.save_source(
            book_hash,
            digest,
            {
                "schemaVersion": 2,
                "bookUrl": book_url,
                "bookTitle": "导出测试书",
                "bookHash": book_hash,
                "chapterUrl": f"{book_url}#ch-{index}",
                "chapterIndex": index,
                "chapterTitle": chapter_title,
                "paragraphs": [segment["text"]],
                "contentDigest": digest,
                "includesTitle": False,
            },
        )
        store.write_segment(book_hash, digest, segment["segmentId"], opus)
        store.save_manifest_atomic(
            book_hash,
            digest,
            {
                "schemaVersion": 2,
                "packVersion": 1,
                "bookUrl": book_url,
                "bookHash": book_hash,
                "chapterUrl": f"{book_url}#ch-{index}",
                "chapterIndex": index,
                "chapterTitle": chapter_title,
                "contentDigest": digest,
                "includesTitle": False,
                "audioCodec": "opus",
                "sampleRate": SAMPLE_RATE,
                "warnCount": 0,
                "segments": [segment],
            },
        )
        store.upsert_job_and_chapters(
            f"job_{book_hash[:8]}_{digest[:8]}",
            book_hash,
            book_url,
            [
                {
                    "contentDigest": digest,
                    "chapterIndex": index,
                    "chapterTitle": chapter_title,
                }
            ],
            "导出测试书",
        )
        store.mark_chapter_ready(book_hash, digest, 1)
        digests.append(digest)
    return book_hash, digests


# ---------------------------------------------------------------------------
# 1. FFMETADATA author support
# ---------------------------------------------------------------------------
def test_build_ffmetadata_adds_escaped_artist() -> None:
    metadata = build_ffmetadata(
        "书名=甲",
        [{"chapterTitle": "第一章", "startMs": 0, "endMs": 1000}],
        author="作者;乙 # 1",
    )
    assert metadata.startswith(";FFMETADATA1\n")
    assert "title=书名\\=甲" in metadata
    assert "artist=作者\\;乙 \\# 1" in metadata
    assert "artist=" not in build_ffmetadata("书名", [])


# ---------------------------------------------------------------------------
# 2. Export: title, author, chapter gap, cover art
# ---------------------------------------------------------------------------
def test_export_book_audio_applies_title_author_and_chapter_gap(
    env: SimpleNamespace,
) -> None:
    book_hash, _ = _seed_book(env, "gap-book")
    output_dir = env.tmp_path / "gap-exports"

    result = export_book_audio(
        env.pack_store,
        book_hash,
        fmt="mp3",
        output_dir=output_dir,
        title="  我的书名  ",
        author="某位作者",
        chapter_gap_ms=500,
    )

    path = Path(result["outputPath"])
    assert path.is_file()
    assert path.name.startswith("我的书名_")
    assert result["chaptersExported"] == 2
    # 400 ms chapter + 500 ms inter-chapter gap + 400 ms chapter.
    assert result["totalDurationMs"] == 1300
    assert result["sizeBytes"] == path.stat().st_size


def test_export_book_audio_rejects_invalid_chapter_gap(env: SimpleNamespace) -> None:
    book_hash, _ = _seed_book(env, "bad-gap-book", chapters=1)
    for invalid in (-1, 5001):
        with pytest.raises(ValueError):
            export_book_audio(
                env.pack_store,
                book_hash,
                fmt="mp3",
                output_dir=env.tmp_path / "bad-gap",
                chapter_gap_ms=invalid,
            )


def test_export_book_audio_embeds_cover_and_rejects_missing_cover(
    env: SimpleNamespace,
) -> None:
    book_hash, _ = _seed_book(env, "cover-book", chapters=1)
    cover = env.tmp_path / "cover.png"
    cover.write_bytes(PNG_BYTES)
    output_dir = env.tmp_path / "cover-exports"

    for fmt in ("mp3", "m4b"):
        result = export_book_audio(
            env.pack_store,
            book_hash,
            fmt=fmt,
            output_dir=output_dir,
            title="封面书",
            author="封面作者",
            cover_path=str(cover),
        )
        path = Path(result["outputPath"])
        assert path.is_file()
        assert path.stat().st_size > 0
        assert PNG_BYTES[:8] in path.read_bytes()

    with pytest.raises(ValueError):
        export_book_audio(
            env.pack_store,
            book_hash,
            fmt="mp3",
            output_dir=output_dir,
            cover_path=str(env.tmp_path / "missing.png"),
        )


# ---------------------------------------------------------------------------
# 3. Export endpoint validation and normal export
# ---------------------------------------------------------------------------
def test_export_endpoint_validates_and_exports(env: SimpleNamespace) -> None:
    book_hash, _ = _seed_book(env, "api-export-book")
    output_dir = env.tmp_path / "api-exports"

    async def scenario() -> None:
        async with _client(env.app) as client:
            for payload in (
                {"chapterGapMs": -1},
                {"chapterGapMs": 6000},
                {"chapterGapMs": "250"},
                {"coverPath": str(env.tmp_path / "nope.png")},
            ):
                response = await client.post(
                    f"/api/desktop/books/{book_hash}/export",
                    headers=env.headers,
                    json=payload,
                )
                assert response.status_code == 400, (payload, response.text)

            response = await client.post(
                f"/api/desktop/books/{book_hash}/export",
                headers=env.headers,
                json={
                    "format": "mp3",
                    "outputDir": str(output_dir),
                    "title": "接口书名",
                    "author": "接口作者",
                    "chapterGapMs": 250,
                },
            )
            assert response.status_code == 200, response.text
            record = await _wait_task(
                client, env.headers, response.json()["task_id"]
            )
            assert record["status"] == "completed", record
            result = record["result"]
            assert Path(result["outputPath"]).name.startswith("接口书名_")
            assert result["totalDurationMs"] == 400 + 250 + 400
            assert Path(result["outputPath"]).is_file()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4. Graceful engine restart
# ---------------------------------------------------------------------------
def test_graceful_restart_restarts_immediately_when_idle(
    env: SimpleNamespace,
) -> None:
    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.post(
                "/api/desktop/engine/graceful-restart", headers=env.headers
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["scheduled"] is False
            assert body["restarted"] is True
            assert body["status"]["state"] == "ready"

    asyncio.run(scenario())
    assert env.supervisor.restart_calls == [False]


def test_graceful_restart_waits_for_active_slot_then_resumes_worker(
    env: SimpleNamespace,
) -> None:
    worker = env.worker
    worker._active_slots = 1

    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.post(
                "/api/desktop/engine/graceful-restart", headers=env.headers
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["scheduled"] is True
            assert body["restarted"] is False
            assert worker.is_paused is True
            assert env.supervisor.restart_calls == []

            # The in-flight sentence has landed; the background waiter must
            # restart the engine and let the queue continue.
            worker._active_slots = 0
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not env.supervisor.restart_calls:
                await asyncio.sleep(0.05)
            assert env.supervisor.restart_calls == [False]
            assert worker.is_paused is False

    asyncio.run(scenario())
