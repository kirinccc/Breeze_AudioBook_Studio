"""Regression tests for phone-to-PC synthesis queue and config fixes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import StudioConfig
from app.main import create_app
from app.pipeline.worker import StudioWorker
from app.store.pack_store import PackStore
from app.store.voice_store import VoiceStore


class _StubProvider:
    provider_name = "fake"

    async def health(self) -> dict[str, str]:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict[str, str]]:
        return []

    async def close(self) -> None:
        return None


def test_resubmitting_failed_chapter_requeues_it_while_preserving_ready_and_active(
    tmp_path: Path,
) -> None:
    store = PackStore(tmp_path / "data")
    book_hash = "1e242a09ff73bb193500c066edbae4fc"
    failed_digest = "aaaaaaaaaaaaaaaa"
    ready_digest = "bbbbbbbbbbbbbbbb"
    active_digest = "cccccccccccccccc"

    store.upsert_job_and_chapters(
        "job_1",
        book_hash,
        "https://example.com/book/1",
        [
            {
                "contentDigest": failed_digest,
                "chapterIndex": 1,
                "chapterUrl": "/ch/1",
                "chapterTitle": "第一章",
            },
            {
                "contentDigest": ready_digest,
                "chapterIndex": 2,
                "chapterUrl": "/ch/2",
                "chapterTitle": "第二章",
            },
            {
                "contentDigest": active_digest,
                "chapterIndex": 3,
                "chapterUrl": "/ch/3",
                "chapterTitle": "第三章",
            },
        ],
        book_title="测试书",
    )

    store.mark_chapter_failed(book_hash, failed_digest, "Connection refused")
    store.mark_chapter_ready(book_hash, ready_digest, pack_version=100)
    store.update_chapter_progress(book_hash, active_digest, status="synthesizing")

    # Re-submit all three chapters (e.g. phone retries pushing after fixing engine).
    enqueued = store.upsert_job_and_chapters(
        "job_2",
        book_hash,
        "https://example.com/book/1",
        [
            {
                "contentDigest": failed_digest,
                "chapterIndex": 1,
                "chapterUrl": "/ch/1",
                "chapterTitle": "第一章（重推）",
            },
            {
                "contentDigest": ready_digest,
                "chapterIndex": 2,
                "chapterUrl": "/ch/2",
                "chapterTitle": "第二章",
            },
            {
                "contentDigest": active_digest,
                "chapterIndex": 3,
                "chapterUrl": "/ch/3",
                "chapterTitle": "第三章",
            },
        ],
        book_title="测试书",
    )

    assert enqueued == 2
    failed_row = store.get_chapter_status(book_hash, failed_digest)
    ready_row = store.get_chapter_status(book_hash, ready_digest)
    active_row = store.get_chapter_status(book_hash, active_digest)

    assert failed_row is not None
    assert failed_row["status"] == "pending"
    assert failed_row["error_message"] == ""
    assert failed_row["chapter_title"] == "第一章（重推）"

    assert ready_row is not None
    assert ready_row["status"] == "ready"

    assert active_row is not None
    assert active_row["status"] == "synthesizing"

    next_row = store.get_next_pending_chapter()
    assert next_row is not None
    assert next_row["content_digest"] == failed_digest


def test_put_desktop_config_hot_reloads_voice_store_dirs(tmp_path: Path) -> None:
    old_voices = tmp_path / "old_voices"
    new_voices = tmp_path / "new_voices"
    new_seeds = tmp_path / "new_seeds"
    new_voices.mkdir()
    new_seeds.mkdir()
    (new_voices / "catalog_meta.json").write_text(
        json.dumps(
            {
                "voices": [
                    {
                        "voice_id": "narrator_demo",
                        "name": "测试旁白",
                        "description": "demo",
                        "voice_type": "builtin",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "config.yaml"
    cfg = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(old_voices),
        seed_wavs_dir=str(tmp_path / "old_seeds"),
    )
    secret = "test-desktop-secret"
    app = create_app(
        config=cfg,
        provider=_StubProvider(),
        start_worker=False,
        desktop_secret=secret,
        config_path=cfg_path,
    )

    assert app.state.voice_store.load_catalog() == []

    with TestClient(app) as client:
        resp = client.put(
            "/api/desktop/config",
            headers={"X-Desktop-Secret": secret},
            json={
                "voices_dir": str(new_voices),
                "seed_wavs_dir": str(new_seeds),
            },
        )
        assert resp.status_code == 200
        assert resp.json()["saved"] is True

    assert app.state.voice_store.voices_dir == new_voices
    assert app.state.voice_store.seed_wavs_dir == new_seeds
    catalog = app.state.voice_store.load_catalog()
    assert len(catalog) == 1
    assert catalog[0]["voice_id"] == "narrator_demo"


def test_worker_waits_while_supervisor_is_starting(tmp_path: Path) -> None:
    class _FakeSupervisor:
        def __init__(self) -> None:
            self.state = "starting"

    store = PackStore(tmp_path / "data")
    book_hash = "2f242a09ff73bb193500c066edbae4fd"
    digest = "dddddddddddddddd"
    store.upsert_job_and_chapters(
        "job_wait",
        book_hash,
        "https://example.com/book/2",
        [
            {
                "contentDigest": digest,
                "chapterIndex": 1,
                "chapterUrl": "/ch/1",
                "chapterTitle": "第一章",
            }
        ],
    )

    supervisor = _FakeSupervisor()
    worker = StudioWorker(
        store,
        _StubProvider(),
        VoiceStore(tmp_path / "voices", tmp_path / "seeds"),
        config=StudioConfig(data_dir=str(tmp_path / "data")),
        supervisor=supervisor,
    )

    processed: list[str] = []
    done_event = asyncio.Event()

    async def _fake_process(bh: str, cd: str) -> None:
        processed.append(cd)
        store.mark_chapter_ready(bh, cd, pack_version=1)
        done_event.set()

    worker.process_chapter = _fake_process  # type: ignore[method-assign]

    async def _exercise() -> None:
        await worker.start()
        try:
            await asyncio.sleep(0.15)
            assert processed == []

            supervisor.state = "ready"
            worker.notify()
            await asyncio.wait_for(done_event.wait(), timeout=2.0)
            assert processed == [digest]
        finally:
            await worker.stop()

    asyncio.run(_exercise())


def test_audio_post_run_ffmpeg_sets_create_no_window_on_win32(
    monkeypatch,
) -> None:
    import subprocess
    from app.pipeline import audio_post

    captured: dict[str, object] = {}

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(audio_post.subprocess, "run", _fake_run)
    monkeypatch.setattr(audio_post.sys, "platform", "win32")
    monkeypatch.setattr(
        audio_post.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False
    )

    audio_post._run_ffmpeg(["ffmpeg", "-version"], b"")
    assert captured["kwargs"]["creationflags"] == 0x08000000


def test_desktop_config_exposes_resolved_storage_dirs_and_persists_export_dir(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "audiobooks"
    custom_export = tmp_path / "my_exports"
    cfg_path = tmp_path / "config.yaml"
    cfg = StudioConfig(data_dir=str(data_dir))
    secret = "test-desktop-secret"
    app = create_app(
        config=cfg,
        provider=_StubProvider(),
        start_worker=False,
        desktop_secret=secret,
        config_path=cfg_path,
    )

    with TestClient(app) as client:
        res1 = client.get(
            "/api/desktop/config", headers={"X-Desktop-Secret": secret}
        )
        assert res1.status_code == 200
        body1 = res1.json()
        assert Path(body1["resolvedDataDir"]) == data_dir
        assert Path(body1["resolvedExportDir"]) == data_dir / "exports"

        res2 = client.put(
            "/api/desktop/config",
            headers={"X-Desktop-Secret": secret},
            json={"export_dir": str(custom_export)},
        )
        assert res2.status_code == 200
        assert res2.json()["needs_app_restart"] is False
        assert res2.json()["config"]["export_dir"] == str(custom_export)

        res3 = client.get(
            "/api/desktop/config", headers={"X-Desktop-Secret": secret}
        )
        assert res3.status_code == 200
        assert Path(res3.json()["resolvedExportDir"]) == custom_export


