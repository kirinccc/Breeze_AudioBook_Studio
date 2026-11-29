"""Stage 4 tests: OpenAI-compatible provider and multi-engine isolation.

Every network call is served by :class:`httpx.MockTransport`, so the suite
never touches the network.  The Stage 4 pipeline test does exercise the real
FFmpeg postprocessor, mirroring the other stage tests.
"""

from __future__ import annotations

import array
import asyncio
import hashlib
import io
import json
import math
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import StudioConfig
from app.main import build_tts_provider, create_app
from app.pipeline.audio_post import SAMPLE_RATE, pcm_to_wav_bytes
from app.providers.openai_compat import OpenAiCompatProvider

BASE_URL = "http://mock-tts.local/v1"
API_KEY = "stage4-secret"
BOOK_URL = "https://example.com/books/stage4"

MOCK_VOICES = [
    {
        "voice_id": "compat_zh_male",
        "name": "旁白·兼容男声",
        "description": "OpenAI 兼容男声",
        "voice_type": "personal",
        "gender": "M",
        "ageGroup": "adult",
    },
    {
        "voice_id": "compat_zh_female",
        "name": "兼容温柔女声",
        "description": "OpenAI 兼容女声",
        "voice_type": "personal",
        "gender": "F",
        "ageGroup": "adult",
    },
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _sine_pcm(
    duration_ms: float = 2000.0,
    frequency: float = 220.0,
    amplitude: float = 9000.0,
) -> bytes:
    """Return deterministic 24 kHz s16le mono PCM."""
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    samples = array.array("h")
    for index in range(frames):
        value = int(
            round(amplitude * math.sin(2.0 * math.pi * frequency * index / SAMPLE_RATE))
        )
        samples.append(max(-32768, min(32767, value)))
    return samples.tobytes()


def _assert_ogg_opus(data: bytes) -> None:
    assert data.startswith(b"OggS")
    assert b"OpusHead" in data[:200]


class _MockTtsServer:
    """Tiny in-process OpenAI-compatible speech server."""

    def __init__(self, pcm: bytes | None = None) -> None:
        self.pcm = pcm if pcm is not None else _sine_pcm(600.0)
        self.voices = [dict(voice) for voice in MOCK_VOICES]
        self.health_status = 200
        self.requests: list[httpx.Request] = []
        self.speech_bodies: list[dict] = []

    def wav(self) -> bytes:
        return pcm_to_wav_bytes(self.pcm, SAMPLE_RATE)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/health"):
            if self.health_status != 200:
                return httpx.Response(
                    self.health_status, json={"detail": "not found"}
                )
            return httpx.Response(200, json={"status": "ok"})
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "tts-1"}]})
        if path.endswith("/voices"):
            return httpx.Response(
                200, json={"voices": [dict(voice) for voice in self.voices]}
            )
        if path.endswith("/audio/speech"):
            self.speech_bodies.append(json.loads(request.content))
            return httpx.Response(
                200, content=self.wav(), headers={"content-type": "audio/wav"}
            )
        return httpx.Response(404, json={"detail": f"unexpected path {path}"})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler), trust_env=False
        )

    def provider(self, **kwargs) -> OpenAiCompatProvider:
        return OpenAiCompatProvider(
            BASE_URL, api_key=API_KEY, http_client=self.client(), **kwargs
        )


# ---------------------------------------------------------------------------
# OpenAiCompatProvider
# ---------------------------------------------------------------------------
def test_openai_compat_provider_health_voices_and_wav_pcm():
    server = _MockTtsServer()
    provider = server.provider()

    async def scenario() -> None:
        try:
            health = await provider.health()
            assert health["status"] == "ok"
            assert health["provider"] == "openai-compat"

            voices = await provider.list_voices()
            assert [voice["voice_id"] for voice in voices] == [
                "compat_zh_male",
                "compat_zh_female",
            ]

            pcm = await provider.synthesize_pcm(
                "你好，兼容引擎。",
                "compat_zh_female",
                instruction="温柔地",
                seed=7,
            )
            # The 24 kHz WAV header must be stripped back to raw s16le PCM.
            assert pcm == server.pcm
            assert server.wav().startswith(b"RIFF")
            assert len(server.speech_bodies) == 1
            body = server.speech_bodies[0]
            assert body["model"] == "tts-1"
            assert body["input"] == "你好，兼容引擎。"
            assert body["voice"] == "compat_zh_female"
            assert body["instructions"] == "温柔地"
            assert body["seed"] == 7
            assert body["response_format"] == "wav"

            speech_request = server.requests[-1]
            assert speech_request.headers["authorization"] == f"Bearer {API_KEY}"
            assert speech_request.headers["content-type"] == "application/json"

            # A missing /health endpoint must fall back to /models.
            server.health_status = 404
            server.requests.clear()
            fallback = await provider.health()
            assert fallback["status"] == "ok"
            assert [request.url.path for request in server.requests] == [
                "/v1/health",
                "/v1/models",
            ]
        finally:
            await provider.close()

    asyncio.run(scenario())


def test_openai_compat_provider_design_not_implemented():
    server = _MockTtsServer()
    provider = server.provider()

    async def scenario() -> None:
        try:
            with pytest.raises(NotImplementedError):
                await provider.synthesize_design_pcm("你好", "温柔女声")
            with pytest.raises(NotImplementedError):
                await provider.register_voice(
                    "测试音色", pcm_to_wav_bytes(server.pcm), "你好"
                )
        finally:
            await provider.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Full pipeline with the compat engine injected
# ---------------------------------------------------------------------------
def test_build_tts_provider_and_full_pipeline_isolation(tmp_path):
    server = _MockTtsServer(pcm=_sine_pcm(2000.0))
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        tts_provider="openai-compat",
        compat_tts_base_url=BASE_URL,
        compat_tts_api_key=API_KEY,
        compat_tts_model="tts-1",
        compat_tts_format="wav",
        chapter_title_announce=False,
        max_quality_retries=0,
    )

    provider = build_tts_provider(config)
    assert isinstance(provider, OpenAiCompatProvider)
    assert provider.provider_name == "openai-compat"
    assert provider.base_url == BASE_URL
    assert provider.model == "tts-1"
    assert provider.api_key == API_KEY
    assert provider.response_format == "wav"

    # Bind the provider built from StudioConfig to the in-memory upstream.
    asyncio.run(provider._client.aclose())
    mock_client = server.client()
    provider._client = mock_client
    provider._owns_client = False

    app = create_app(config=config, provider=provider, start_worker=False)
    app.state.voice_store.save_catalog([dict(voice) for voice in MOCK_VOICES])
    book_hash = hashlib.md5(BOOK_URL.encode("utf-8")).hexdigest()

    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        health_body = health.json()
        assert health_body["provider"] == "openai-compat"
        assert health_body["upstream"]["status"] == "ok"
        assert health_body["voice_count"] == len(MOCK_VOICES)

        voices = client.get("/v1/voices")
        assert voices.status_code == 200
        voice_ids = {voice["voice_id"] for voice in voices.json()["voices"]}
        assert {"compat_zh_male", "compat_zh_female"} <= voice_ids

        stream = client.post(
            "/v1/text-to-speech/compat_zh_female/stream",
            json={
                "text": "你好，兼容引擎。",
                "instructions": "温柔地",
                "seed": 7,
            },
        )
        assert stream.status_code == 200, stream.text
        assert stream.headers["content-type"].split(";")[0] == "audio/ogg"
        _assert_ogg_opus(stream.content)

        submitted = client.post(
            "/api/studio/jobs",
            json={
                "jobId": "job_stage4",
                "bookUrl": BOOK_URL,
                "bookTitle": "兼容引擎测试书",
                "chapters": [
                    {
                        "chapterUrl": f"{BOOK_URL}/chapter/1",
                        "chapterIndex": 0,
                        "chapterTitle": "第一章 兼容引擎",
                        "paragraphs": ["夜色沉了下来，风穿过长廊。"],
                    }
                ],
            },
        )
        assert submitted.status_code == 200, submitted.text
        job = submitted.json()
        assert job["enqueued"] == 1
        assert job["bookHash"] == book_hash

        chapters = client.get(f"/api/studio/books/{book_hash}/chapters")
        assert chapters.status_code == 200
        chapters_body = chapters.json()
        assert chapters_body["total"] == 1
        content_digest = chapters_body["chapters"][0]["contentDigest"]

        # The HTTP app is started without its background worker, so drive the
        # chapter explicitly inside the TestClient event loop.
        client.portal.call(
            app.state.worker.process_chapter, book_hash, content_digest
        )

        manifest_response = client.get(
            f"/api/studio/packs/{book_hash}/{content_digest}/manifest"
        )
        assert manifest_response.status_code == 200, manifest_response.text
        manifest = manifest_response.json()
        assert manifest["audioCodec"] == "opus"
        assert manifest["sampleRate"] == 48000
        assert manifest["ttsProvider"] == "openai-compat"
        assert manifest["warnCount"] == 0
        assert len(manifest["segments"]) == 1
        segment = manifest["segments"][0]
        assert segment["segmentId"] == "seg_000"
        assert segment["qualityFlag"] == "ok"
        assert segment["voiceId"] in voice_ids

        segment_audio = client.get(
            f"/api/studio/packs/{book_hash}/{content_digest}"
            f"/segments/{segment['segmentId']}.opus"
        )
        assert segment_audio.status_code == 200
        assert segment_audio.headers["content-type"].split(";")[0] == "audio/ogg"
        _assert_ogg_opus(segment_audio.content)

        pack = client.get(
            f"/api/studio/packs/{book_hash}/{content_digest}.zip"
        )
        assert pack.status_code == 200
        assert pack.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(pack.content)) as archive:
            names = set(archive.namelist())
            assert {"manifest.json", "seg_000.opus"} <= names
            _assert_ogg_opus(archive.read("seg_000.opus"))

        regenerated = client.post(
            f"/api/studio/packs/{book_hash}/{content_digest}"
            "/segments/seg_000/regen",
            json={},
        )
        assert regenerated.status_code == 200, regenerated.text
        regenerated_body = regenerated.json()
        assert regenerated_body["packVersion"] > manifest["packVersion"]
        assert regenerated_body["segment"]["segmentId"] == "seg_000"
        _assert_ogg_opus(
            client.get(
                f"/api/studio/packs/{book_hash}/{content_digest}"
                "/segments/seg_000.opus"
            ).content
        )

        home = client.get("/")
        assert home.status_code == 200
        assert "text/html" in home.headers["content-type"]
        assert "Breeze Studio" in home.text

        bake = client.post(
            "/api/studio/voices/bake",
            json={
                "voice_id": "compat_zh_female",
                "name": "测试音色",
                "description": "温柔女声",
                "sample_text": "你好，世界。",
                "cfg_scale": 3.5,
                "seed": 42,
                "save": True,
            },
        )
        assert bake.status_code == 501

        client.portal.call(mock_client.aclose)
