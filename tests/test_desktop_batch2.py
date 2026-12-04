"""Unit tests for the Batch 2 desktop API, importer, exporter and task manager.

The suite is hermetic: a deterministic in-memory TTS provider replaces the
engine, the worker's Opus codec is stubbed where synthesis speed matters, and
real FFmpeg is only exercised by the MP3/M4B export test that must prove actual
files on disk.  Nothing touches the network or a running ``breeze-server``.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from app.config import (
    BASE_DIR,
    StudioConfig,
    mask_secret,
    resolve_workspace_dir,
)
from app.main import create_app
from app.pipeline import worker as worker_module
from app.pipeline.audio_post import (
    SAMPLE_RATE,
    pcm_to_wav_bytes,
    postprocess_pcm_to_opus,
)
from app.pipeline.exporter import build_ffmetadata
from app.pipeline.splitter import compute_content_digest
from app.store.pack_store import HASH_RE

DESKTOP_SECRET = "desk-secret"
STUDIO_TOKEN = "lan-token"
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})

GB18030_TXT = (
    "第一章 初见\n"
    "这是第一章的内容。\n"
    "他抬头看向天空。\n"
    "\n"
    "第二章 重逢\n"
    "这是第二章的内容。\n"
)
CUSTOM_TXT = (
    "== Start ==\n"
    "第一段正文内容。\n"
    "== Next ==\n"
    "第二段正文内容。\n"
)


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------
def _fake_pcm(duration_ms: float, seed: int = 0) -> bytes:
    """Deterministic s16le PCM whose amplitude depends on ``seed``."""
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    value = 1800 + (int(seed) % 11) * 97
    return value.to_bytes(2, "little", signed=True) * frames


class FakeTtsProvider:
    """Deterministic provider used everywhere the real engine would be called."""

    provider_name = "fake"

    def __init__(self, synth_ms: float = 2000.0, design_ms: float = 300.0) -> None:
        self.synth_ms = synth_ms
        self.design_ms = design_ms
        self.synth_calls: list[dict] = []
        self.design_calls: list[dict] = []
        self.registered: list[dict] = []
        self.server_voices: list[dict] = []

    async def health(self) -> dict:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict]:
        return [dict(voice) for voice in self.server_voices]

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
            {
                "text": text,
                "voice_id": voice_id,
                "instruction": instruction,
                "seed": seed,
            }
        )
        return _fake_pcm(self.synth_ms, int(seed or 42))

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
        return _fake_pcm(self.design_ms, int(seed or 42))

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
        return {
            "voice_id": str((metadata or {}).get("voice_id") or f"upstream_{len(self.registered)}"),
            "name": name,
        }


class FakeSupervisor:
    """Minimal engine supervisor capturing voice-change and config hooks."""

    def __init__(self) -> None:
        self.needs_restart_for_voices = False
        self.updated_configs: list[StudioConfig] = []
        self.cleared_channels: list[str] = []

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

    def update_config(self, config: StudioConfig) -> None:
        self.updated_configs.append(config)

    def mark_voices_changed(self) -> None:
        self.needs_restart_for_voices = True

    def get_logs(
        self, channel: str = "studio", since: int = 0, limit: int = 500
    ) -> dict:
        return {
            "entries": [
                {
                    "seq": 1,
                    "channel": channel,
                    "level": "INFO",
                    "message": "engine ready",
                }
            ],
            "next_seq": 1,
        }

    def clear_logs(self, channel: str = "studio") -> None:
        self.cleared_channels.append(channel)


@pytest.fixture()
def env(tmp_path: Path) -> SimpleNamespace:
    """A fully hermetic desktop app backed by ``tmp_path``."""
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        studio_token=STUDIO_TOKEN,
        llm_api_key="sk-live-secret-0123456789",
        compat_tts_api_key="compat-secret-abcdef",
        port=8081,
        max_segment_chars=150,
        tts_parallel_slots=1,
        chapter_title_announce=False,
        max_quality_retries=0,
    )
    provider = FakeTtsProvider()
    supervisor = FakeSupervisor()
    config_path = tmp_path / "config.yaml"
    app = create_app(
        config=config,
        provider=provider,
        start_worker=False,
        desktop_secret=DESKTOP_SECRET,
        supervisor=supervisor,
        config_path=config_path,
    )
    return SimpleNamespace(
        tmp_path=tmp_path,
        config=config,
        config_path=config_path,
        provider=provider,
        supervisor=supervisor,
        app=app,
        headers={"X-Desktop-Secret": DESKTOP_SECRET},
        pack_store=app.state.pack_store,
        cast_store=app.state.cast_store,
        voice_store=app.state.voice_store,
        worker=app.state.worker,
        manager=app.state.task_manager,
    )


def _client(app, client=None) -> httpx.AsyncClient:
    """ASGI-backed client; ``client`` overrides the peer address."""
    transport = (
        httpx.ASGITransport(app=app)
        if client is None
        else httpx.ASGITransport(app=app, client=client)
    )
    return httpx.AsyncClient(transport=transport, base_url="http://studio.test")


async def _wait_task_http(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    task_id: str,
    timeout: float = 20.0,
) -> dict:
    """Poll ``GET /api/desktop/tasks/{id}`` until the task is terminal."""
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


async def _wait_task_manager(manager, task_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    record: dict | None = None
    while time.monotonic() < deadline:
        record = manager.get_task(task_id)
        if record is not None and record["status"] in TERMINAL_STATUSES:
            return record
        await asyncio.sleep(0.01)
    raise AssertionError(f"task {task_id} did not finish: {record}")


def _stub_worker_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the worker's FFmpeg codec with deterministic containers."""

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


def _real_opus(duration_ms: float = 400.0) -> bytes:
    """Encode genuine Ogg/Opus bytes with the real FFmpeg for export tests."""
    return postprocess_pcm_to_opus(_fake_pcm(duration_ms, 3), SAMPLE_RATE, "24k", "")


def _segment(
    segment_id: str,
    *,
    speaker: str = "旁白",
    voice_id: str = "voice_narrator",
    duration_ms: int = 400,
    tts_text: str = "测试内容。",
    is_dialogue: bool = False,
) -> dict:
    return {
        "segmentId": segment_id,
        "paragraphIndex": 0,
        "segmentIndex": int(segment_id.rsplit("_", 1)[-1]),
        "isLastInParagraph": True,
        "charOffsetInParagraph": 0,
        "charLength": len(tts_text),
        "text": tts_text,
        "ttsText": tts_text,
        "isDialogue": is_dialogue,
        "speaker": speaker,
        "voiceId": voice_id,
        "voiceName": voice_id,
        "emotion": "",
        "vocalTag": "",
        "seed": 42,
        "audioFile": f"{segment_id}.opus",
        "durationMs": duration_ms,
        "pauseAfterMs": 0,
        "qualityFlag": "ok",
        "qualityNote": "",
    }


def _seed_pack(
    env: SimpleNamespace,
    book_hash: str,
    content_digest: str,
    *,
    status: str = "ready",
    chapter_title: str = "第一章",
    chapter_index: int = 0,
    book_title: str = "测试书",
    segments: list[dict] | None = None,
    payload: bytes = b"OggS-segment",
) -> None:
    """Write source + manifest + segment audio and register the chapter row."""
    store = env.pack_store
    book_url = f"local://{book_hash}"
    segments = segments or [_segment("seg_000")]
    store.save_source(
        book_hash,
        content_digest,
        {
            "schemaVersion": 2,
            "bookUrl": book_url,
            "bookTitle": book_title,
            "bookHash": book_hash,
            "chapterUrl": f"{book_url}#ch-{chapter_index}",
            "chapterIndex": chapter_index,
            "chapterTitle": chapter_title,
            "paragraphs": [segment["text"] for segment in segments],
            "contentDigest": content_digest,
            "includesTitle": False,
        },
    )
    for segment in segments:
        store.write_segment(
            book_hash, content_digest, segment["segmentId"], payload
        )
    store.save_manifest_atomic(
        book_hash,
        content_digest,
        {
            "schemaVersion": 2,
            "packVersion": 1,
            "bookUrl": book_url,
            "bookHash": book_hash,
            "chapterUrl": f"{book_url}#ch-{chapter_index}",
            "chapterIndex": chapter_index,
            "chapterTitle": chapter_title,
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
                "chapterIndex": chapter_index,
                "chapterTitle": chapter_title,
            }
        ],
        book_title,
    )
    if status == "ready":
        store.mark_chapter_ready(book_hash, content_digest, 1)
    else:
        store.update_chapter_progress(book_hash, content_digest, status=status)


def _build_epub_bytes() -> bytes:
    """A minimal, spec-shaped EPUB 2 archive with two XHTML chapters."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            "<rootfiles><rootfile full-path=\"OEBPS/content.opf\" "
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        archive.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>EPUB 测试书</dc:title></metadata>"
            '<manifest><item id="ch1" href="ch1.xhtml" '
            'media-type="application/xhtml+xml"/>'
            '<item id="ch2" href="ch2.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="ch1"/><itemref idref="ch2"/></spine>'
            "</package>",
        )
        archive.writestr(
            "OEBPS/ch1.xhtml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            "<title>第一章</title></head><body><h1>第一章</h1>"
            "<p>第一章的正文段落。</p><p>第二段内容。</p></body></html>",
        )
        archive.writestr(
            "OEBPS/ch2.xhtml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            "<title>第二章</title></head><body><h1>第二章</h1>"
            "<p>第二章的正文段落。</p></body></html>",
        )
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# 1. Auth layering and LAN isolation
# ---------------------------------------------------------------------------
def test_auth_layering_and_lan_isolation(env: SimpleNamespace) -> None:
    async def scenario() -> None:
        async with _client(env.app) as client:
            assert (await client.get("/")).status_code == 200
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/library")).status_code != 401

            desktop = {"X-Desktop-Secret": DESKTOP_SECRET}
            lan = {"X-Studio-Token": STUDIO_TOKEN}

            assert (
                await client.get("/api/studio/books", headers=desktop)
            ).status_code == 200
            assert (
                await client.get("/api/studio/books", headers=lan)
            ).status_code == 200
            assert (await client.get("/api/studio/books")).status_code == 401

            assert (
                await client.get("/api/desktop/config", headers=desktop)
            ).status_code == 200
            assert (
                await client.get("/api/desktop/config", headers=lan)
            ).status_code == 403
            assert (await client.get("/api/desktop/config")).status_code == 403
            assert (
                await client.get(
                    "/api/desktop/config",
                    headers={"X-Desktop-Secret": "wrong-secret"},
                )
            ).status_code == 403

        # A remote peer is rejected even with the correct desktop secret.
        async with _client(env.app, client=("192.168.1.88", 54321)) as remote:
            response = await remote.get(
                "/api/desktop/config", headers={"X-Desktop-Secret": DESKTOP_SECRET}
            )
            assert response.status_code == 403

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 2. Workspace resolution, masking and 3-tier hot reload
# ---------------------------------------------------------------------------
def test_resolve_workspace_dir_covers_all_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "explicit" / "config.yaml"
    assert resolve_workspace_dir(explicit) == explicit.parent.resolve()

    env_path = tmp_path / "envws" / "config.yaml"
    monkeypatch.setenv("BREEZE_STUDIO_CONFIG", str(env_path))
    assert resolve_workspace_dir() == env_path.parent.resolve()

    monkeypatch.delenv("BREEZE_STUDIO_CONFIG", raising=False)
    assert resolve_workspace_dir(frozen=False) == BASE_DIR

    portable_dir = tmp_path / "portable"
    portable_dir.mkdir()
    (portable_dir / "portable.flag").write_text("", encoding="utf-8")
    assert resolve_workspace_dir(
        frozen=True, executable_path=portable_dir / "InkPaperStudio.exe"
    ) == (portable_dir / "workspace")

    installed_dir = tmp_path / "installed"
    installed_dir.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    assert resolve_workspace_dir(
        frozen=True, executable_path=installed_dir / "InkPaperStudio.exe"
    ) == (tmp_path / "LocalAppData" / "InkPaperStudio")


def test_get_config_masks_secrets(env: SimpleNamespace) -> None:
    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.get(
                "/api/desktop/config", headers=env.headers
            )
            assert response.status_code == 200
            body = response.json()
            assert Path(body["configPath"]) == env.config_path
            assert Path(body["workspaceDir"]).resolve() == env.tmp_path.resolve()

            config = body["config"]
            for field in ("llm_api_key", "studio_token", "compat_tts_api_key"):
                assert field not in config
                assert config[f"has_{field}"] is True
                assert config[f"{field}_masked"] == mask_secret(
                    getattr(env.config, field)
                )
            assert "****" in config["llm_api_key_masked"]
            serialized = json.dumps(config, ensure_ascii=False)
            for secret in (
                env.config.llm_api_key,
                env.config.studio_token,
                env.config.compat_tts_api_key,
            ):
                assert secret not in serialized

    asyncio.run(scenario())


def test_put_config_hot_engine_app_tiers_and_yaml(env: SimpleNamespace) -> None:
    async def put(client: httpx.AsyncClient, payload: dict) -> dict:
        response = await client.put(
            "/api/desktop/config", headers=env.headers, json=payload
        )
        assert response.status_code == 200, response.text
        return response.json()

    def saved() -> dict:
        return yaml.safe_load(env.config_path.read_text(encoding="utf-8"))

    async def scenario() -> None:
        async with _client(env.app) as client:
            hot = await put(client, {"max_segment_chars": 222})
            assert hot["saved"] is True
            assert hot["needs_engine_restart"] is False
            assert hot["needs_app_restart"] is False
            assert saved()["max_segment_chars"] == 222

            engine = await put(client, {"tts_parallel_slots": 3})
            assert engine["needs_engine_restart"] is True
            assert engine["needs_app_restart"] is False
            assert saved()["tts_parallel_slots"] == 3

            app_flags = await put(client, {"port": 9099})
            assert app_flags["needs_app_restart"] is True
            assert saved()["port"] == 9099
            assert env.config.port == 9099

    asyncio.run(scenario())


def test_put_config_hot_studio_token_is_enforced_immediately(
    env: SimpleNamespace,
) -> None:
    async def scenario() -> None:
        async with _client(env.app) as client:
            old_token = {"X-Studio-Token": STUDIO_TOKEN}
            assert (
                await client.get("/api/studio/books", headers=old_token)
            ).status_code == 200

            response = await client.put(
                "/api/desktop/config",
                headers=env.headers,
                json={"studio_token": "fresh-token"},
            )
            assert response.status_code == 200
            body = response.json()
            assert body["needs_engine_restart"] is False
            assert body["needs_app_restart"] is False

            assert (
                await client.get("/api/studio/books", headers=old_token)
            ).status_code == 401
            assert (
                await client.get(
                    "/api/studio/books",
                    headers={"X-Studio-Token": "fresh-token"},
                )
            ).status_code == 200
            assert (
                await client.get("/api/studio/books", headers=env.headers)
            ).status_code == 200

    asyncio.run(scenario())
    assert env.config.studio_token == "fresh-token"
    saved = yaml.safe_load(env.config_path.read_text(encoding="utf-8"))
    assert saved["studio_token"] == "fresh-token"


def test_put_config_preserves_masked_secret(env: SimpleNamespace) -> None:
    original = env.config.llm_api_key
    masked = mask_secret(original)
    assert masked != original

    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.put(
                "/api/desktop/config",
                headers=env.headers,
                json={"llm_api_key": masked, "llm_model": "gpt-test"},
            )
            assert response.status_code == 200
            assert response.json()["config"]["llm_api_key_masked"] == masked

    asyncio.run(scenario())
    assert env.config.llm_api_key == original
    saved = yaml.safe_load(env.config_path.read_text(encoding="utf-8"))
    assert saved["llm_api_key"] == original
    assert saved["llm_model"] == "gpt-test"


# ---------------------------------------------------------------------------
# 3. Async task manager: inference mutex and cooperative cancellation
# ---------------------------------------------------------------------------
def test_exclusive_task_pauses_and_resumes_worker(env: SimpleNamespace) -> None:
    async def scenario() -> None:
        worker, manager = env.worker, env.manager
        started = asyncio.Event()
        release = asyncio.Event()
        observed: list[bool] = []

        async def runner(ctx) -> dict:
            observed.append(worker.is_paused)
            started.set()
            await release.wait()
            return {"done": True}

        record = manager.submit(
            "batch_regen", runner, exclusive_inference=True
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        assert observed == [True]
        assert worker.is_paused is True

        release.set()
        done = await _wait_task_manager(manager, record["task_id"])
        assert done["status"] == "completed"
        assert done["result"] == {"done": True}
        assert worker.is_paused is False

    asyncio.run(scenario())


def test_cancel_endpoint_cancels_running_task_and_resumes_worker(
    env: SimpleNamespace,
) -> None:
    async def scenario() -> None:
        worker, manager = env.worker, env.manager
        started = asyncio.Event()

        async def runner(ctx) -> None:
            started.set()
            while True:
                ctx.check_cancelled()
                await asyncio.sleep(0.01)

        record = manager.submit(
            "export_audio", runner, exclusive_inference=True
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        assert worker.is_paused is True

        async with _client(env.app) as client:
            response = await client.post(
                f"/api/desktop/tasks/{record['task_id']}/cancel",
                headers=env.headers,
            )
            assert response.status_code == 200
            assert response.json()["task_id"] == record["task_id"]

            missing = await client.post(
                "/api/desktop/tasks/task_missing/cancel", headers=env.headers
            )
            assert missing.status_code == 404

        done = await _wait_task_manager(manager, record["task_id"])
        assert done["status"] == "cancelled"
        assert worker.is_paused is False

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4. Local book importer and deduplicating enqueue
# ---------------------------------------------------------------------------
def test_parse_local_txt_gb18030_and_custom_regex(env: SimpleNamespace) -> None:
    raw = GB18030_TXT.encode("gb18030")
    txt_path = env.tmp_path / "gb18030_book.txt"
    txt_path.write_bytes(raw)

    # ASCII heading markers survive any legacy-codec decode, so this GB18030
    # file exercises the custom-regex path regardless of charset detection.
    custom_raw = CUSTOM_TXT.encode("gb18030")
    custom_path = env.tmp_path / "custom_book.txt"
    custom_path.write_bytes(custom_raw)

    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.post(
                "/api/desktop/books/parse-local",
                headers=env.headers,
                json={"filePath": str(txt_path)},
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["format"] == "txt"
            assert body["encoding"] == "gb18030"
            assert body["bookUrl"] == (
                f"local://{hashlib.sha256(raw).hexdigest()[:16]}"
            )
            assert len(body["bookUrl"].removeprefix("local://")) == 16
            assert body["bookHash"] == hashlib.md5(
                body["bookUrl"].encode("utf-8")
            ).hexdigest()
            assert body["totalChapters"] == 2
            assert [c["chapterTitle"] for c in body["chapters"]] == [
                "第一章 初见",
                "第二章 重逢",
            ]
            for chapter in body["chapters"]:
                assert HASH_RE.fullmatch(chapter["contentDigest"])
                assert chapter["chapterUrl"] == (
                    f"{body['bookUrl']}#ch-{chapter['chapterIndex']}"
                )

            custom = await client.post(
                "/api/desktop/books/parse-local",
                headers=env.headers,
                json={
                    "filePath": str(custom_path),
                    "chapterRegex": r"^== .* ==$",
                },
            )
            assert custom.status_code == 200, custom.text
            custom_body = custom.json()
            assert custom_body["totalChapters"] == 2
            assert [c["chapterTitle"] for c in custom_body["chapters"]] == [
                "== Start ==",
                "== Next ==",
            ]

    asyncio.run(scenario())


def test_parse_local_epub_upload(env: SimpleNamespace) -> None:
    epub_bytes = _build_epub_bytes()

    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.post(
                "/api/desktop/books/parse-local",
                headers=env.headers,
                files={
                    "file": (
                        "sample.epub",
                        epub_bytes,
                        "application/epub+zip",
                    )
                },
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["format"] == "epub"
            assert body["bookTitle"] == "EPUB 测试书"
            assert body["bookUrl"] == (
                f"local://{hashlib.sha256(epub_bytes).hexdigest()[:16]}"
            )
            assert body["bookHash"] == hashlib.md5(
                body["bookUrl"].encode("utf-8")
            ).hexdigest()
            assert body["totalChapters"] == 2
            for chapter in body["chapters"]:
                assert HASH_RE.fullmatch(chapter["contentDigest"])
                assert chapter["paragraphs"]
                assert chapter["chapterIndex"] in {0, 1}

    asyncio.run(scenario())


def test_import_enqueue_skips_ready_chapters(env: SimpleNamespace) -> None:
    raw = GB18030_TXT.encode("gb18030")
    txt_path = env.tmp_path / "enqueue_book.txt"
    txt_path.write_bytes(raw)

    async def scenario() -> None:
        async with _client(env.app) as client:
            parsed = (
                await client.post(
                    "/api/desktop/books/parse-local",
                    headers=env.headers,
                    json={"filePath": str(txt_path)},
                )
            ).json()
            payload = {
                "bookUrl": parsed["bookUrl"],
                "bookHash": parsed["bookHash"],
                "bookTitle": parsed["bookTitle"],
                "chapters": parsed["chapters"],
            }
            first = await client.post(
                "/api/desktop/books/import-enqueue",
                headers=env.headers,
                json=payload,
            )
            assert first.status_code == 200, first.text
            assert first.json()["enqueued"] == 2
            assert first.json()["skippedReady"] == 0

            body = first.json()
            ready_digest = parsed["chapters"][0]["contentDigest"]
            env.pack_store.mark_chapter_ready(
                body["bookHash"], ready_digest, 1
            )

            second = await client.post(
                "/api/desktop/books/import-enqueue",
                headers=env.headers,
                json=payload,
            )
            assert second.status_code == 200, second.text
            second_body = second.json()
            assert second_body["bookHash"] == body["bookHash"]
            assert second_body["skippedReady"] == 1
            assert second_body["enqueued"] == 1
            assert second_body["total"] == 2

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5. Space management and the 409 active-chapter guard
# ---------------------------------------------------------------------------
def test_delete_pack_conflict_then_ready_cleanup(env: SimpleNamespace) -> None:
    book_hash = hashlib.md5(b"local://delete-pack").hexdigest()
    digest = compute_content_digest(["第一章内容。"], "第一章")[0]
    _seed_pack(
        env, book_hash, digest, status="synthesizing", payload=b"opus-pack-bytes"
    )

    async def scenario() -> None:
        async with _client(env.app) as client:
            for active_status in ("synthesizing", "directing"):
                env.pack_store.update_chapter_progress(
                    book_hash, digest, status=active_status
                )
                conflict = await client.delete(
                    f"/api/desktop/packs/{book_hash}/{digest}",
                    headers=env.headers,
                )
                assert conflict.status_code == 409
                assert (
                    env.pack_store.get_chapter_status(book_hash, digest)
                    is not None
                )

            env.pack_store.update_chapter_progress(
                book_hash, digest, status="ready"
            )
            response = await client.delete(
                f"/api/desktop/packs/{book_hash}/{digest}", headers=env.headers
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["deleted"] is True
            assert body["bookHash"] == book_hash
            assert body["contentDigest"] == digest
            assert body["freedBytes"] > 0
            assert not (env.pack_store.packs_dir / book_hash / digest).exists()
            assert env.pack_store.get_chapter_status(book_hash, digest) is None

    asyncio.run(scenario())


def test_delete_book_conflict_then_pending_cleanup_with_cast(
    env: SimpleNamespace,
) -> None:
    book_hash = hashlib.md5(b"local://delete-book").hexdigest()
    digest = compute_content_digest(["第一章内容。"], "第一章")[0]
    _seed_pack(
        env, book_hash, digest, status="directing", payload=b"opus-book-bytes"
    )
    env.cast_store.save_cast(
        book_hash, [{"name": "甲", "voice_id": "voice_1", "lockedByUser": True}]
    )
    cast_path = env.cast_store.cast_path(book_hash)
    assert cast_path.is_file()

    async def scenario() -> None:
        async with _client(env.app) as client:
            for active_status in ("directing", "synthesizing"):
                env.pack_store.update_chapter_progress(
                    book_hash, digest, status=active_status
                )
                conflict = await client.delete(
                    f"/api/desktop/books/{book_hash}", headers=env.headers
                )
                assert conflict.status_code == 409
                assert (
                    env.pack_store.get_chapter_status(book_hash, digest)
                    is not None
                )

            env.pack_store.update_chapter_progress(
                book_hash, digest, status="pending"
            )
            response = await client.delete(
                f"/api/desktop/books/{book_hash}",
                headers=env.headers,
                params={"deleteCast": "true"},
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["deleted"] is True
            assert body["bookHash"] == book_hash
            assert body["freedBytes"] > 0

    asyncio.run(scenario())
    assert not cast_path.exists()
    assert not (env.pack_store.packs_dir / book_hash).exists()
    assert env.pack_store.get_book(book_hash) is None


# ---------------------------------------------------------------------------
# 6. Audio export: FFMETADATA escaping and real MP3 / M4B files
# ---------------------------------------------------------------------------
def test_build_ffmetadata_escapes_special_characters() -> None:
    metadata = build_ffmetadata(
        "a=b;c#d\\e\nf",
        [
            {
                "chapterTitle": "ch=1; #2\\3\n4",
                "startMs": 0,
                "endMs": 1000,
            }
        ],
    )

    assert metadata.startswith(";FFMETADATA1\n")
    # Values escape ``=``, ``;``, ``#``, ``\`` and newlines.
    assert "a\\=b\\;c\\#d\\\\e\\\nf" in metadata
    assert "ch\\=1\\; \\#2\\\\3\\\n4" in metadata
    assert "a=b;c#d" not in metadata
    assert "[CHAPTER]" in metadata
    assert "TIMEBASE=1/1000" in metadata
    assert "START=0" in metadata
    assert "END=1000" in metadata


def test_export_mp3_and_m4b_produce_real_files(env: SimpleNamespace) -> None:
    book_hash = hashlib.md5(b"local://export-book").hexdigest()
    opus = _real_opus(400)
    for index, title in enumerate(("第一章", "第二章")):
        digest = compute_content_digest([f"第{index + 1}段正文内容。"], title)[0]
        _seed_pack(
            env,
            book_hash,
            digest,
            status="ready",
            chapter_title=title,
            chapter_index=index,
            book_title="导出测试书",
            segments=[
                _segment(
                    "seg_000",
                    tts_text=f"第{index + 1}段正文内容。",
                    duration_ms=400,
                )
            ],
            payload=opus,
        )

    output_dir = env.tmp_path / "exports"

    async def scenario() -> None:
        async with _client(env.app) as client:
            for fmt in ("mp3", "m4b"):
                response = await client.post(
                    f"/api/desktop/books/{book_hash}/export",
                    headers=env.headers,
                    json={"format": fmt, "outputDir": str(output_dir)},
                )
                assert response.status_code == 200, response.text
                record = await _wait_task_http(
                    client, env.headers, response.json()["task_id"]
                )
                assert record["status"] == "completed", record
                result = record["result"]
                assert result["format"] == fmt
                assert result["chaptersExported"] == 2
                path = Path(result["outputPath"])
                assert path.is_file()
                assert path.suffix == f".{fmt}"
                assert path.stat().st_size > 0
                assert result["sizeBytes"] == path.stat().st_size

    asyncio.run(scenario())
    assert list(output_dir.glob("*.mp3"))
    assert list(output_dir.glob("*.m4b"))


# ---------------------------------------------------------------------------
# 7. Batch segment regen and cast-wide regen
# ---------------------------------------------------------------------------
def test_batch_regen_async_updates_segments_and_pack_version(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    book_hash = hashlib.md5(b"local://batch-regen").hexdigest()
    digest = compute_content_digest(["甲说话。", "乙说话。"], "第一章")[0]
    segments = [
        _segment("seg_000", speaker="甲", voice_id="voice_old", tts_text="甲说话。"),
        _segment("seg_001", speaker="乙", voice_id="voice_old", tts_text="乙说话。"),
    ]
    _seed_pack(env, book_hash, digest, segments=segments)
    old_version = env.pack_store.load_manifest(book_hash, digest)["packVersion"]

    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.post(
                f"/api/desktop/packs/{book_hash}/{digest}/batch-regen",
                headers=env.headers,
                json={
                    "segmentIds": ["seg_000", "seg_001"],
                    "speaker": "丙",
                    "voiceId": "voice_new",
                },
            )
            assert response.status_code == 200, response.text
            record = await _wait_task_http(
                client, env.headers, response.json()["task_id"]
            )
            assert record["status"] == "completed", record
            result = record["result"]
            assert result["regenerated"] == 2
            assert result["packVersion"] > old_version

    asyncio.run(scenario())

    manifest = env.pack_store.load_manifest(book_hash, digest)
    assert manifest["packVersion"] > old_version
    assert [segment["speaker"] for segment in manifest["segments"]] == [
        "丙",
        "丙",
    ]
    assert all(
        segment["voiceId"] == "voice_new" for segment in manifest["segments"]
    )


def test_cast_regen_all_async_regenerates_character_dialogue(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    book_hash = hashlib.md5(b"local://cast-regen").hexdigest()
    digest = compute_content_digest(["Alice line.", "Bob line."], "第一章")[0]
    segments = [
        _segment("seg_000", speaker="Alice", voice_id="voice_alice"),
        _segment("seg_001", speaker="Bob", voice_id="voice_bob"),
        _segment("seg_002", speaker="Alice", voice_id="voice_alice"),
    ]
    _seed_pack(env, book_hash, digest, segments=segments)

    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.post(
                f"/api/desktop/books/{book_hash}/cast/Alice/regen-all",
                headers=env.headers,
                json={"voiceId": "voice_cast"},
            )
            assert response.status_code == 200, response.text
            record = await _wait_task_http(
                client, env.headers, response.json()["task_id"]
            )
            assert record["status"] == "completed", record
            result = record["result"]
            assert result["character"] == "Alice"
            assert result["voiceId"] == "voice_cast"
            assert result["regenerated"] == 2

    asyncio.run(scenario())

    manifest = env.pack_store.load_manifest(book_hash, digest)
    by_id = {segment["segmentId"]: segment for segment in manifest["segments"]}
    assert by_id["seg_000"]["voiceId"] == "voice_cast"
    assert by_id["seg_002"]["voiceId"] == "voice_cast"
    assert by_id["seg_001"]["voiceId"] == "voice_bob"


# ---------------------------------------------------------------------------
# 8. Cast dirty-data audit and clean
# ---------------------------------------------------------------------------
def test_cast_audit_reports_without_writing_then_clean_backs_up(
    env: SimpleNamespace,
) -> None:
    book_hash = hashlib.md5(b"local://dirty-casts").hexdigest()
    dirty_entries = [
        {"name": "旁白", "lineCount": 99},
        {"name": "解释道", "lineCount": 2, "lockedByUser": False},
        {
            "name": "张三",
            "gender": "M",
            "voice_id": "char_f_adult_cold",
            "voiceName": "清冷御姐",
            "lineCount": 10,
            "lockedByUser": False,
        },
        {
            "name": "李四",
            "gender": "F",
            "voice_id": "char_f_adult_gentle",
            "voiceName": "温柔知性",
            "lineCount": 8,
            "lockedByUser": False,
        },
    ]
    cast_path = env.cast_store.cast_path(book_hash)
    cast_path.parent.mkdir(parents=True, exist_ok=True)
    original_text = json.dumps(dirty_entries, ensure_ascii=False, indent=2) + "\n"
    cast_path.write_text(original_text, encoding="utf-8")

    async def scenario() -> None:
        async with _client(env.app) as client:
            audit = await client.get("/api/desktop/casts/audit", headers=env.headers)
            assert audit.status_code == 200
            audit_body = audit.json()
            assert audit_body["totalFiles"] == 1
            assert audit_body["issuesCount"] >= 3
            assert audit_body["items"][0]["file"] == cast_path.name
            assert audit_body["items"][0]["changes"]

            clean = await client.post("/api/desktop/casts/clean", headers=env.headers)
            assert clean.status_code == 200
            clean_body = clean.json()
            assert clean_body["cleaned"] is True
            assert clean_body["totalFiles"] == 1
            assert clean_body["changesCount"] >= 3

    asyncio.run(scenario())

    backup_path = cast_path.with_name(f"{cast_path.name}.bak")
    assert backup_path.is_file()
    assert backup_path.read_text(encoding="utf-8") == original_text

    cleaned = json.loads(cast_path.read_text(encoding="utf-8"))
    assert [entry["name"] for entry in cleaned] == ["张三", "李四"]
    zhang = next(entry for entry in cleaned if entry["name"] == "张三")
    assert zhang["voice_id"] == ""
    assert zhang["voiceName"] == ""
    li = next(entry for entry in cleaned if entry["name"] == "李四")
    assert li["voice_id"] == "char_f_adult_gentle"


# ---------------------------------------------------------------------------
# 9. Default voices, async bake, personal clone and delete
# ---------------------------------------------------------------------------
def test_default_voices_returns_24_presets(env: SimpleNamespace) -> None:
    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.get(
                "/api/desktop/voices/defaults", headers=env.headers
            )
            assert response.status_code == 200
            body = response.json()
            assert body["total"] == 36
            assert len(body["voices"]) == 36
            assert body["readyCount"] == 0
            first = body["voices"][0]
            assert first["voiceId"] == "narr_male_steady"
            assert first["ready"] is False
            for key in ("name", "gender", "age", "description", "seed", "tags"):
                assert key in first

    asyncio.run(scenario())


def test_bake_selected_default_voice_marks_restart(env: SimpleNamespace) -> None:
    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.post(
                "/api/desktop/voices/defaults/bake",
                headers=env.headers,
                json={"voiceIds": ["narr_male_steady"]},
            )
            assert response.status_code == 200, response.text
            record = await _wait_task_http(
                client, env.headers, response.json()["task_id"]
            )
            assert record["status"] == "completed", record
            result = record["result"]
            assert result["total"] == 1
            assert result["baked"] == 1
            assert result["voiceIds"] == ["narr_male_steady"]

            status = await client.get(
                "/api/desktop/engine/status", headers=env.headers
            )
            assert status.status_code == 200
            assert status.json()["needs_restart_for_voices"] is True

    asyncio.run(scenario())

    assert len(env.provider.design_calls) == 1
    assert len(env.provider.registered) == 1
    catalog = env.voice_store.load_catalog()
    assert len(catalog) == 1
    assert catalog[0]["name"] == "旁白·沉稳男声"
    assert env.supervisor.needs_restart_for_voices is True


def test_clone_and_delete_personal_voice(env: SimpleNamespace) -> None:
    wav_bytes = pcm_to_wav_bytes(_fake_pcm(200), SAMPLE_RATE)
    wav_path = env.tmp_path / "ref.wav"
    wav_path.write_bytes(wav_bytes)

    async def scenario() -> None:
        async with _client(env.app) as client:
            json_clone = await client.post(
                "/api/desktop/voices/clone",
                headers=env.headers,
                json={
                    "name": "我的音色",
                    "refText": "参考文本",
                    "wavPath": str(wav_path),
                    "voiceId": "my_voice",
                    "tags": ["温柔", "测试"],
                },
            )
            assert json_clone.status_code == 200, json_clone.text
            json_body = json_clone.json()
            assert json_body["saved"] is True
            assert json_body["voice_id"] == "my_voice"

            upload_clone = await client.post(
                "/api/desktop/voices/clone",
                headers=env.headers,
                data={
                    "name": "上传音色",
                    "refText": "上传参考文本",
                    "voiceId": "my_voice_2",
                },
                files={"file": ("ref.wav", wav_bytes, "audio/wav")},
            )
            assert upload_clone.status_code == 200, upload_clone.text
            assert upload_clone.json()["voice_id"] == "my_voice_2"

    asyncio.run(scenario())
    assert env.supervisor.needs_restart_for_voices is True
    catalog = {
        entry["voice_id"]: entry for entry in env.voice_store.load_catalog()
    }
    assert set(catalog) == {"my_voice", "my_voice_2"}
    assert catalog["my_voice"]["tags"] == ["温柔", "测试"]

    breeze_file = env.voice_store.voices_dir / "my_voice.breeze"
    breeze_file.parent.mkdir(parents=True, exist_ok=True)
    breeze_file.write_bytes(b"voice payload")

    async def delete_scenario() -> None:
        async with _client(env.app) as client:
            response = await client.delete(
                "/api/desktop/voices/my_voice", headers=env.headers
            )
            assert response.status_code == 200
            body = response.json()
            assert body["deleted"] is True
            assert body["needs_engine_restart"] is True

            missing = await client.delete(
                "/api/desktop/voices/missing_voice", headers=env.headers
            )
            assert missing.status_code == 404

    asyncio.run(delete_scenario())
    assert not breeze_file.exists()
    remaining = {entry["voice_id"] for entry in env.voice_store.load_catalog()}
    assert remaining == {"my_voice_2"}


# ---------------------------------------------------------------------------
# 10. Pair info, metrics and logs
# ---------------------------------------------------------------------------
def test_pair_info_metrics_and_logs(env: SimpleNamespace) -> None:
    async def scenario() -> None:
        async with _client(env.app) as client:
            pair = await client.get(
                "/api/desktop/pair-info", headers=env.headers
            )
            assert pair.status_code == 200
            pair_body = pair.json()
            assert isinstance(pair_body["lanIps"], list)
            assert pair_body["studioUrl"].startswith("http://")
            assert pair_body["studioUrl"].endswith(f":{env.config.port}")
            assert pair_body["selectedIp"] in (
                pair_body["lanIps"] or ["127.0.0.1"]
            )
            assert pair_body["hasToken"] is True
            assert "<svg" in pair_body["qrSvg"]

            metrics = await client.get(
                "/api/desktop/metrics", headers=env.headers
            )
            assert metrics.status_code == 200
            metrics_body = metrics.json()
            for key in (
                "paused",
                "active_slots",
                "max_slots",
                "chars_per_sec",
                "speed_x",
                "rtf",
                "queue",
                "active_tasks",
            ):
                assert key in metrics_body
            assert metrics_body["paused"] is False
            assert metrics_body["active_tasks"] == 0
            assert metrics_body["max_slots"] == 1
            assert set(metrics_body["queue"]) >= {
                "pending",
                "directing",
                "synthesizing",
                "ready",
                "failed",
            }

            logs = await client.get(
                "/api/desktop/logs",
                headers=env.headers,
                params={"channel": "engine", "limit": 10},
            )
            assert logs.status_code == 200
            logs_body = logs.json()
            assert isinstance(logs_body["entries"], list)
            assert logs_body["next_seq"] == 1
            assert logs_body["entries"][0]["channel"] == "engine"

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 11. Worker dual-pause, slot drain and task dedupe (Slice 2A)
# ---------------------------------------------------------------------------
def test_user_pause_survives_exclusive_task(env: SimpleNamespace) -> None:
    async def scenario() -> None:
        worker, manager = env.worker, env.manager
        started = asyncio.Event()
        release = asyncio.Event()
        observed: list[tuple[bool, bool]] = []

        async def runner(ctx) -> dict:
            observed.append((worker.is_paused, worker.is_system_held))
            started.set()
            await release.wait()
            return {"done": True}

        record = manager.submit(
            "batch_regen", runner, exclusive_inference=True
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        assert observed == [(True, True)]
        assert worker.is_user_paused is False

        # The user pauses manually while the exclusive task is running.
        worker.pause()
        assert worker.is_user_paused is True

        release.set()
        done = await _wait_task_manager(manager, record["task_id"])
        assert done["status"] == "completed"
        assert worker.is_user_paused is True
        assert worker.is_paused is True
        assert worker.is_system_held is False

        worker.resume()
        assert worker.is_paused is False

    asyncio.run(scenario())


def test_system_hold_drains_active_slot_mid_chapter(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    book_hash = hashlib.md5(b"local://dual-pause-drain").hexdigest()
    texts = ["第一句内容。", "第二句内容。", "第三句内容。"]
    digest = compute_content_digest(texts, "第一章")[0]
    segments = [
        _segment(f"seg_{index:03d}", tts_text=text)
        for index, text in enumerate(texts)
    ]
    _seed_pack(env, book_hash, digest, status="pending", segments=segments)
    env.pack_store.save_plan(
        book_hash,
        digest,
        {"schemaVersion": 2, "segments": segments},
    )

    async def scenario() -> None:
        worker, provider = env.worker, env.provider
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        original = provider.synthesize_pcm
        calls: list[str] = []

        async def blocking_synthesize(text: str, **kwargs) -> bytes:
            calls.append(text)
            if len(calls) == 1:
                first_started.set()
                await release_first.wait()
            return await original(text=text, **kwargs)

        provider.synthesize_pcm = blocking_synthesize  # type: ignore[method-assign]
        chapter_task = asyncio.create_task(
            worker.process_chapter(book_hash, digest)
        )
        await asyncio.wait_for(first_started.wait(), timeout=5)
        assert worker.active_slots == 1
        assert len(calls) == 1

        # A system hold arrives while the first segment is in flight; the
        # chapter must not wait for the whole chapter to finish.
        worker.acquire_system_hold()
        assert worker.is_system_held is True
        assert worker.is_paused is True

        release_first.set()
        assert await worker.wait_slots_idle(timeout=5) is True
        assert worker.active_slots == 0
        assert len(calls) == 1  # later segments have not started yet
        assert chapter_task.done() is False

        worker.release_system_hold()
        await asyncio.wait_for(chapter_task, timeout=10)
        assert len(calls) == 3

    asyncio.run(scenario())


def test_regenerate_segment_under_system_hold_does_not_deadlock(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    book_hash = hashlib.md5(b"local://hold-regen").hexdigest()
    digest = compute_content_digest(["甲说话。"], "第一章")[0]
    _seed_pack(
        env,
        book_hash,
        digest,
        segments=[_segment("seg_000", tts_text="甲说话。")],
    )

    async def scenario() -> None:
        worker = env.worker
        worker.pause()
        worker.acquire_system_hold()
        try:
            result = await asyncio.wait_for(
                worker.regenerate_segment(
                    book_hash,
                    digest,
                    "seg_000",
                    voice_id="voice_hold",
                ),
                timeout=5,
            )
        finally:
            worker.release_system_hold()
            worker.resume()
        assert isinstance(result, dict)
        assert worker.is_paused is False

    asyncio.run(scenario())
    manifest = env.pack_store.load_manifest(book_hash, digest)
    assert manifest["segments"][0]["voiceId"] == "voice_hold"


def test_graceful_restart_does_not_override_user_pause(
    env: SimpleNamespace,
) -> None:
    restart_calls: list[bool] = []
    env.supervisor.restart = lambda wait=False: restart_calls.append(wait)

    async def scenario() -> None:
        worker = env.worker
        worker.pause()
        assert worker.is_user_paused is True

        async with _client(env.app) as client:
            # Idle path: restart immediately, preserving the manual pause.
            response = await client.post(
                "/api/desktop/engine/graceful-restart", headers=env.headers
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["scheduled"] is False
            assert body["restarted"] is True
            assert restart_calls == [False]
            assert worker.is_user_paused is True
            assert worker.is_system_held is False

            # Busy path: acquire a system hold and drain the active slot.
            worker._active_slots = 1
            response = await client.post(
                "/api/desktop/engine/graceful-restart", headers=env.headers
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["scheduled"] is True
            assert body["restarted"] is False
            assert worker.is_user_paused is True
            assert worker.is_system_held is True

            worker._active_slots = 0
            worker._slots_idle_event.set()
            pending = env.app.state.graceful_restart_task
            assert pending is not None
            await asyncio.wait_for(pending, timeout=5)
            assert restart_calls == [False, False]
            assert worker.is_user_paused is True
            assert worker.is_system_held is False

        worker.resume()

    asyncio.run(scenario())


def test_submit_dedupe_key_is_idempotent_while_active(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_worker_audio(monkeypatch)
    book_hash = hashlib.md5(b"local://dedupe-submit").hexdigest()
    digest = compute_content_digest(["甲说话。"], "第一章")[0]
    _seed_pack(
        env,
        book_hash,
        digest,
        segments=[_segment("seg_000", tts_text="甲说话。")],
    )

    async def scenario() -> None:
        provider, manager = env.provider, env.manager
        original = provider.synthesize_pcm
        gate = asyncio.Event()

        async def gated_synthesize(text: str, **kwargs) -> bytes:
            await gate.wait()
            return await original(text=text, **kwargs)

        provider.synthesize_pcm = gated_synthesize  # type: ignore[method-assign]
        url = f"/api/desktop/packs/{book_hash}/{digest}/batch-regen"
        payload = {"segmentIds": ["seg_000"], "voiceId": "voice_dedupe"}

        async with _client(env.app) as client:
            first = await client.post(url, headers=env.headers, json=payload)
            assert first.status_code == 200, first.text
            second = await client.post(url, headers=env.headers, json=payload)
            assert second.status_code == 200, second.text
            first_id = first.json()["task_id"]
            assert second.json()["task_id"] == first_id

            gate.set()
            done = await _wait_task_http(client, env.headers, first_id)
            assert done["status"] == "completed", done

            third = await client.post(url, headers=env.headers, json=payload)
            assert third.status_code == 200, third.text
            third_id = third.json()["task_id"]
            assert third_id != first_id
            done = await _wait_task_http(client, env.headers, third_id)
            assert done["status"] == "completed", done

        # Whitespace around a key is normalised before comparison.
        block = asyncio.Event()

        async def runner(ctx) -> None:
            await block.wait()

        first_record = manager.submit(
            "export_audio", runner, dedupe_key="  export:key  "
        )
        duplicate = manager.submit(
            "export_audio", runner, dedupe_key="export:key"
        )
        assert duplicate["task_id"] == first_record["task_id"]
        block.set()
        await _wait_task_manager(manager, first_record["task_id"])

    asyncio.run(scenario())


def test_get_metrics_exposes_pause_sources(env: SimpleNamespace) -> None:
    worker = env.worker
    metrics = worker.get_metrics()
    assert metrics["user_paused"] is False
    assert metrics["system_held"] is False
    assert metrics["paused"] is False

    worker.pause()
    metrics = worker.get_metrics()
    assert metrics["paused"] is True
    assert metrics["user_paused"] is True
    assert metrics["system_held"] is False
    worker.resume()

    worker.acquire_system_hold()
    metrics = worker.get_metrics()
    assert metrics["paused"] is True
    assert metrics["user_paused"] is False
    assert metrics["system_held"] is True
    worker.release_system_hold()
    assert env.worker.get_metrics()["paused"] is False


# ---------------------------------------------------------------------------
# Slice 2B: voice dirty marks and cast sample-line lookup
# ---------------------------------------------------------------------------
def test_voice_writes_mark_supervisor_dirty(env: SimpleNamespace) -> None:
    async def scenario() -> None:
        async with _client(env.app) as client:
            preview_only = await client.post(
                "/api/studio/voices/bake",
                headers=env.headers,
                json={
                    "name": "试听音色",
                    "description": "低沉男声",
                    "sample_text": "这是样音。",
                    "save": False,
                },
            )
            assert preview_only.status_code == 200, preview_only.text
            assert preview_only.json()["saved"] is False
            assert env.supervisor.status()["needs_restart_for_voices"] is False

            baked = await client.post(
                "/api/studio/voices/bake",
                headers=env.headers,
                json={
                    "voice_id": "char_baked01",
                    "name": "烘焙音色",
                    "description": "低沉的中文男声",
                    "sample_text": "这是样音。",
                    "save": True,
                },
            )
            assert baked.status_code == 200, baked.text
            assert baked.json()["saved"] is True
            assert env.supervisor.status()["needs_restart_for_voices"] is True

            # Reset to isolate the deprecated preview-save route.
            env.supervisor.needs_restart_for_voices = False
            design = await client.post(
                "/v1/voice-previews/design/stream",
                headers=env.headers,
                json={
                    "voice_description": "温柔的中文女声",
                    "text": "你好，这是声音设计预览。",
                    "seed": 5,
                },
            )
            assert design.status_code == 200, design.text
            generated_id = design.headers["generated-voice-id"]
            saved = await client.post(
                f"/v1/voice-previews/{generated_id}/save",
                headers=env.headers,
                json={"name": "预览音色", "description": "来自预览"},
            )
            assert saved.status_code == 200, saved.text
            assert env.supervisor.status()["needs_restart_for_voices"] is True

    asyncio.run(scenario())


def test_cast_sample_line_matches_name_or_alias(env: SimpleNamespace) -> None:
    book_hash = hashlib.md5(b"local://cast-sample-line").hexdigest()
    lines = ["旁白内容。", "Hello, I am Alice."]
    digest = compute_content_digest(lines, "第一章")[0]
    _seed_pack(
        env,
        book_hash,
        digest,
        segments=[
            _segment("seg_000", speaker="旁白", tts_text=lines[0]),
            _segment("seg_001", speaker="Alice", tts_text=lines[1]),
        ],
    )
    env.cast_store.save_cast(book_hash, [{"name": "Alice", "aliases": ["Ally"]}])

    async def scenario() -> None:
        async with _client(env.app) as client:
            by_name = await client.get(
                f"/api/desktop/books/{book_hash}/cast/Alice/sample-line",
                headers=env.headers,
            )
            assert by_name.status_code == 200, by_name.text
            assert by_name.json() == {"line": lines[1], "contentDigest": digest}

            by_alias = await client.get(
                f"/api/desktop/books/{book_hash}/cast/Ally/sample-line",
                headers=env.headers,
            )
            assert by_alias.status_code == 200, by_alias.text
            assert by_alias.json() == {"line": lines[1], "contentDigest": digest}

            missing = await client.get(
                f"/api/desktop/books/{book_hash}/cast/Nobody/sample-line",
                headers=env.headers,
            )
            assert missing.status_code == 200, missing.text
            assert missing.json() == {"line": "", "contentDigest": None}

            invalid = await client.get(
                "/api/desktop/books/not-a-hash/cast/Alice/sample-line",
                headers=env.headers,
            )
            assert invalid.status_code == 400, invalid.text

    asyncio.run(scenario())


def test_cast_sample_line_skips_chapters_after_the_twentieth(
    env: SimpleNamespace,
) -> None:
    book_hash = hashlib.md5(b"local://cast-sample-line-limit").hexdigest()
    for index in range(21):
        text = f"Chapter {index} line."
        digest = compute_content_digest([text], f"第{index + 1}章")[0]
        _seed_pack(
            env,
            book_hash,
            digest,
            chapter_index=index,
            chapter_title=f"第{index + 1}章",
            segments=[
                _segment(
                    "seg_000",
                    speaker="Alice" if index == 20 else "旁白",
                    tts_text=text,
                )
            ],
        )
    env.cast_store.save_cast(book_hash, [{"name": "Alice"}])

    loaded: list[str] = []
    original = env.pack_store.load_manifest

    def counting(book: str, digest: str):
        loaded.append(digest)
        return original(book, digest)

    env.pack_store.load_manifest = counting  # type: ignore[method-assign]

    async def scenario() -> None:
        async with _client(env.app) as client:
            response = await client.get(
                f"/api/desktop/books/{book_hash}/cast/Alice/sample-line",
                headers=env.headers,
            )
            assert response.status_code == 200, response.text
            # The only matching line lives in the 21st ready chapter.
            assert response.json() == {"line": "", "contentDigest": None}

    asyncio.run(scenario())
    assert len(loaded) == 20
