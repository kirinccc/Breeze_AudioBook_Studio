"""Regression tests for the Sync Protocol v1 contract.

These tests pin the HTTP boundary consumed by the Inkpaper Android client:
``GET /health`` (protocol/app versions, auth introspection, bounded upstream
probes), the minimal ``POST /api/studio/jobs`` payload (chapter-title alias and
optional-field defaults), pack download caching, and the deprecation markers on
the PC-internal routes.

The suite is hermetic: a fake :class:`TtsProvider` supplies deterministic PCM
and FFmpeg is exercised for real, mirroring ``tests/test_stage4.py``.
"""

from __future__ import annotations

import array
import asyncio
import hashlib
import json
import math
import time

import pytest
from fastapi.testclient import TestClient

from app import __version__
from app.config import StudioConfig
from app.main import create_app
from app.pipeline.audio_post import SAMPLE_RATE
from app.providers.base import TtsProvider
from app.store.cast_store import CastStore


BOOK_URL = "https://example.com/books/sync-protocol-v1"
BOOK_HASH = hashlib.md5(BOOK_URL.encode("utf-8")).hexdigest()

CATALOG_VOICES = [
    {
        "voice_id": "voice_narrator",
        "name": "旁白·沉稳男声",
        "description": "沉稳的旁白男声",
        "voice_type": "personal",
        "gender": "M",
        "ageGroup": "adult",
        "language": "zh-CN",
    },
    {
        "voice_id": "voice_lin",
        "name": "清朗少年",
        "description": "清亮活泼的少年男声",
        "voice_type": "personal",
        "gender": "M",
        "ageGroup": "youth",
        "language": "zh-CN",
    },
]


# ---------------------------------------------------------------------------
# Deterministic audio + fake provider
# ---------------------------------------------------------------------------
def _sine_pcm(duration_ms: float = 2000.0) -> bytes:
    """Return deterministic 24 kHz s16le mono PCM."""
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    samples = array.array("h")
    for index in range(frames):
        value = int(
            round(9000.0 * math.sin(2.0 * math.pi * 220.0 * index / SAMPLE_RATE))
        )
        samples.append(max(-32768, min(32767, value)))
    return samples.tobytes()


FAKE_PCM = _sine_pcm()


class SyncFakeProvider(TtsProvider):
    """Offline provider with configurable health/voice probe behaviour."""

    provider_name = "fake"

    def __init__(self) -> None:
        self.health_status = "ok"
        self.health_delay = 0.0
        self.health_exc: Exception | None = None
        self.voices_delay = 0.0
        self.voices_exc: Exception | None = None
        self.synth_calls: list[dict] = []

    async def health(self) -> dict:
        if self.health_delay:
            await asyncio.sleep(self.health_delay)
        if self.health_exc is not None:
            raise self.health_exc
        return {"status": self.health_status, "provider": self.provider_name}

    async def list_voices(self) -> list[dict]:
        if self.voices_delay:
            await asyncio.sleep(self.voices_delay)
        if self.voices_exc is not None:
            raise self.voices_exc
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
        self.synth_calls.append(
            {
                "text": text,
                "voice_id": voice_id,
                "instruction": instruction,
                "cfg_scale": cfg_scale,
                "seed": seed,
            }
        )
        return FAKE_PCM

    async def synthesize_design_pcm(
        self,
        text: str,
        voice_description: str,
        cfg_scale: float = 3.5,
        seed: int | None = None,
    ) -> bytes:
        raise NotImplementedError("voice design is unsupported by the fake")

    async def register_voice(
        self,
        name: str,
        ref_audio_wav: bytes,
        ref_text: str,
        description: str = "",
        metadata: dict[str, str] | None = None,
    ) -> dict:
        raise NotImplementedError("voice registration is unsupported by the fake")


# ---------------------------------------------------------------------------
# App fixture helpers
# ---------------------------------------------------------------------------
def _config(tmp_path, **overrides) -> StudioConfig:
    values = {
        "data_dir": str(tmp_path / "data"),
        "voices_dir": str(tmp_path / "voices"),
        "seed_wavs_dir": str(tmp_path / "seed_wavs"),
        "chapter_title_announce": False,
        "max_quality_retries": 0,
        "director_prefetch_chapters": 0,
    }
    values.update(overrides)
    return StudioConfig(**values)


def _write_catalog(config: StudioConfig) -> None:
    voices_dir = config.resolved_voices_dir()
    voices_dir.mkdir(parents=True, exist_ok=True)
    payload = {"voices": [dict(voice) for voice in CATALOG_VOICES]}
    (voices_dir / "catalog_meta.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _make_app(tmp_path, provider: SyncFakeProvider | None = None, **overrides):
    config = _config(tmp_path, **overrides)
    _write_catalog(config)
    app = create_app(
        config=config,
        provider=provider or SyncFakeProvider(),
        start_worker=False,
    )
    return app, config


# ---------------------------------------------------------------------------
# 1. /health v1 contract
# ---------------------------------------------------------------------------
def test_health_exposes_protocol_and_version_fields(tmp_path):
    app, _config_value = _make_app(tmp_path)

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["protocol_version"] == 1
    assert body["app_version"] == __version__
    assert body["version"] == __version__
    assert body["engine_ready"] is True
    assert body["auth_required"] is False
    assert body["token_valid"] is True
    assert body["upstream"]["status"] == "ok"
    assert body["voice_count"] == len(CATALOG_VOICES)


@pytest.mark.parametrize("status", ["unavailable", "error"])
def test_health_not_engine_ready_when_upstream_reports_failure(tmp_path, status):
    provider = SyncFakeProvider()
    provider.health_status = status
    app, _config_value = _make_app(tmp_path, provider=provider)

    with TestClient(app) as client:
        body = client.get("/health").json()

    assert body["engine_ready"] is False
    assert body["upstream"]["status"] == status


def test_health_not_engine_ready_when_upstream_probe_raises(tmp_path):
    provider = SyncFakeProvider()
    provider.health_exc = RuntimeError("breeze-server offline")
    app, _config_value = _make_app(tmp_path, provider=provider)

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["engine_ready"] is False
    assert body["upstream"]["status"] == "unavailable"
    assert "breeze-server offline" in body["upstream"]["error"]


def test_health_degrades_within_two_seconds_when_upstream_stalls(tmp_path):
    provider = SyncFakeProvider()
    provider.health_delay = 5.0
    provider.voices_delay = 5.0
    app, _config_value = _make_app(tmp_path, provider=provider)

    with TestClient(app) as client:
        started = time.monotonic()
        response = client.get("/health")
        elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert elapsed < 2.0, f"/health blocked for {elapsed:.2f}s"
    body = response.json()
    assert body["engine_ready"] is False
    assert body["upstream"]["status"] == "unavailable"
    # The voice catalog falls back to the local store when list_voices stalls.
    assert body["voice_count"] == len(CATALOG_VOICES)
    assert body["warnings"]


# ---------------------------------------------------------------------------
# 2. /health authentication introspection
# ---------------------------------------------------------------------------
def test_health_is_public_and_reports_token_validity(tmp_path):
    app, _config_value = _make_app(tmp_path, studio_token="s3cret")

    with TestClient(app) as client:
        missing = client.get("/health")
        wrong = client.get("/health", headers={"X-Studio-Token": "wrong"})
        correct = client.get("/health", headers={"X-Studio-Token": "s3cret"})
        api_key = client.get("/health", headers={"xi-api-key": "s3cret"})

    assert missing.status_code == 200
    assert missing.json()["auth_required"] is True
    assert missing.json()["token_valid"] is False
    assert wrong.status_code == 200
    assert wrong.json()["token_valid"] is False
    assert correct.status_code == 200
    assert correct.json()["token_valid"] is True
    assert api_key.status_code == 200
    assert api_key.json()["token_valid"] is True


# ---------------------------------------------------------------------------
# 3. Minimal Android job submission -> worker -> pack download
# ---------------------------------------------------------------------------
def test_minimal_android_job_accepts_title_alias_and_serves_pack(tmp_path):
    app, config = _make_app(tmp_path)
    provider = app.state.provider
    assert isinstance(provider, SyncFakeProvider)

    # The Android payload omits ``cast``: the worker must fall back to the
    # persisted local cast (data/casts/book_{hash}.json) and the voice store.
    CastStore(config.resolved_data_dir()).save_cast(
        BOOK_HASH,
        [
            {
                "name": "林凡",
                "gender": "M",
                "ageGroup": "youth",
                "voiceId": "voice_lin",
                "lockedByUser": True,
            }
        ],
    )

    payload = {
        "bookUrl": BOOK_URL,
        "bookTitle": "同步协议测试书",
        "bookHash": BOOK_HASH,
        "chapters": [
            {
                "chapterUrl": f"{BOOK_URL}/chapter/1",
                "chapterIndex": 0,
                "chapterTitle": "第一章 风起",
                "paragraphs": [
                    "夜色沉了下来，风穿过长廊。",
                    "林凡说道：“走吧。”",
                ],
            },
            {
                "chapterUrl": f"{BOOK_URL}/chapter/2",
                "chapterIndex": 1,
                # Alias accepted via AliasChoices("chapterTitle", "title").
                "title": "第二章 云涌",
                "paragraphs": ["天亮了，山间的雾散去。"],
            },
        ],
    }

    with TestClient(app) as client:
        submitted = client.post("/api/studio/jobs", json=payload)
        assert submitted.status_code == 200, submitted.text
        job = submitted.json()
        assert job["bookHash"] == BOOK_HASH
        assert job["enqueued"] == 2
        assert job["total"] == 2
        assert job["status"] == "queued"

        chapters = client.get(f"/api/studio/books/{BOOK_HASH}/chapters")
        assert chapters.status_code == 200
        chapters_body = chapters.json()
        assert chapters_body["total"] == 2
        titles = {
            item["chapterIndex"]: item["chapterTitle"]
            for item in chapters_body["chapters"]
        }
        assert titles == {0: "第一章 风起", 1: "第二章 云涌"}
        digests = {
            item["chapterIndex"]: item["contentDigest"]
            for item in chapters_body["chapters"]
        }

        # The HTTP app owns no background worker here, so drive it explicitly.
        for digest in digests.values():
            client.portal.call(
                app.state.worker.process_chapter, BOOK_HASH, digest
            )

        statuses = client.get(f"/api/studio/books/{BOOK_HASH}/chapters").json()
        assert statuses["ready"] == 2
        assert all(item["status"] == "ready" for item in statuses["chapters"])

        manifest = client.get(
            f"/api/studio/packs/{BOOK_HASH}/{digests[0]}/manifest"
        ).json()
        assert manifest["chapterTitle"] == "第一章 风起"
        dialogue_voices = {
            segment["voiceId"]
            for segment in manifest["segments"]
            if segment["isDialogue"] and segment["speaker"] == "林凡"
        }
        assert dialogue_voices == {"voice_lin"}

        pack_url = f"/api/studio/packs/{BOOK_HASH}/{digests[0]}.zip"
        pack = client.get(pack_url)
        assert pack.status_code == 200
        assert pack.headers["content-type"] == "application/zip"
        etag = pack.headers["etag"]
        assert etag

        not_modified = client.get(pack_url, headers={"If-None-Match": etag})
        assert not_modified.status_code == 304
        assert not_modified.headers["etag"] == etag


# ---------------------------------------------------------------------------
# 4. PC-internal routes are marked deprecated in the OpenAPI schema
# ---------------------------------------------------------------------------
def test_openapi_marks_pc_internal_routes_deprecated(tmp_path):
    app, _config_value = _make_app(tmp_path)
    paths = app.openapi()["paths"]

    assert paths["/v1/text-to-speech/{voice_id}/stream"]["post"]["deprecated"] is True
    assert (
        paths["/v1/voice-previews/design/stream"]["post"]["deprecated"] is True
    )
    assert (
        paths["/v1/voice-previews/{generated_id}/save"]["post"]["deprecated"]
        is True
    )

    # The public Sync Protocol v1 boundary stays non-deprecated.
    assert paths["/health"]["get"].get("deprecated", False) is False
    assert paths["/v1/voices"]["get"].get("deprecated", False) is False
    assert paths["/api/studio/jobs"]["post"].get("deprecated", False) is False
