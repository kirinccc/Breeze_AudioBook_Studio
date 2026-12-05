"""Stage 1A tests for the Breeze Studio PC bridge.

The suite is hermetic: PCM is synthesised in-process and the HTTP layer runs
against a fake :class:`TtsProvider`, so no GPU or running ``breeze-server`` is
required.  FFmpeg is still exercised for real so the produced Ogg/Opus and MP3
bytes are checked end to end.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import time
from array import array
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.config import StudioConfig
from app.main import create_app
from app.pipeline.audio_post import (
    SAMPLE_RATE,
    compute_clamped_gain_db,
    decode_audio_to_pcm,
    encode_pcm_to_mp3,
    generate_silence_opus,
    measure_rms_dbfs,
    pcm_to_wav_bytes,
    postprocess_pcm_to_opus,
    strip_wav_header_if_needed,
    trim_pcm_silence_for_measurement,
)
from app.providers.base import TtsProvider
from app.providers.breeze_cpp import RealtimePriorityGate, select_cfg_scale


# ---------------------------------------------------------------------------
# Audio helpers
# ---------------------------------------------------------------------------
def _sine_pcm(
    duration_ms: float,
    amplitude: float,
    freq: float = 220.0,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Return mono s16le PCM holding a sine wave of ``amplitude`` peak."""
    frames = max(int(sample_rate * duration_ms / 1000.0), 1)
    samples = array("h")
    for index in range(frames):
        value = int(
            round(amplitude * math.sin(2.0 * math.pi * freq * index / sample_rate))
        )
        samples.append(max(-32768, min(32767, value)))
    return samples.tobytes()


def _silence_pcm(duration_ms: float, sample_rate: int = SAMPLE_RATE) -> bytes:
    return _sine_pcm(duration_ms, 0.0, sample_rate=sample_rate)


def _seconds(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> float:
    return len(pcm) / 2.0 / sample_rate


def _has_mpeg_frame_sync(data: bytes) -> bool:
    """True when ``data`` contains an MPEG audio frame sync word."""
    for index in range(len(data) - 1):
        if data[index] == 0xFF and (data[index + 1] & 0xE0) == 0xE0:
            return True
    return False


# ---------------------------------------------------------------------------
# WAV header handling
# ---------------------------------------------------------------------------
def test_strip_wav_header_from_riff_container():
    pcm = _sine_pcm(60, 8000)
    wav = pcm_to_wav_bytes(pcm, SAMPLE_RATE)

    assert wav[:4] == b"RIFF"
    assert wav[8:12] == b"WAVE"
    assert len(wav) == len(pcm) + 44  # canonical PCM WAV header size

    frames, sample_rate = strip_wav_header_if_needed(wav)
    assert sample_rate == SAMPLE_RATE
    assert frames == pcm


def test_strip_wav_header_returns_headerless_pcm_untouched():
    pcm = _sine_pcm(60, 8000)

    frames, sample_rate = strip_wav_header_if_needed(pcm)
    assert frames == pcm
    assert sample_rate == SAMPLE_RATE

    frames, sample_rate = strip_wav_header_if_needed(pcm, default_sample_rate=16000)
    assert frames == pcm
    assert sample_rate == 16000


def test_strip_wav_header_keeps_embedded_sample_rate():
    pcm = _sine_pcm(80, 7000, sample_rate=16000)
    wav = pcm_to_wav_bytes(pcm, 16000)

    frames, sample_rate = strip_wav_header_if_needed(wav, default_sample_rate=24000)
    assert sample_rate == 16000
    assert frames == pcm


# ---------------------------------------------------------------------------
# Ogg/Opus postprocessing
# ---------------------------------------------------------------------------
def test_postprocess_trims_edge_silence_and_emits_valid_opus():
    speech = _sine_pcm(600, 9000)
    padded = _silence_pcm(400) + speech + _silence_pcm(400)

    audio = postprocess_pcm_to_opus(padded)

    assert audio[:4] == b"OggS"
    assert b"OpusHead" in audio[:256]

    decoded = decode_audio_to_pcm(audio, SAMPLE_RATE)
    duration = _seconds(decoded, SAMPLE_RATE)
    # 600 ms speech plus the 60-180 ms pad the filter chain leaves behind.
    assert 0.63 <= duration <= 0.82, f"unexpected trimmed duration: {duration:.3f}s"


def test_clamped_normalization_preserves_whisper_vs_shout_dynamic_range():
    whisper = _sine_pcm(500, 32768.0 * 10.0 ** (-30.0 / 20.0))
    shout = _sine_pcm(500, 32768.0 * 10.0 ** (-12.0 / 20.0))

    # The whisper must receive more gain, but both gains stay clamped.
    whisper_gain = compute_clamped_gain_db(whisper)
    shout_gain = compute_clamped_gain_db(shout)
    assert whisper_gain == pytest.approx(6.0)
    assert -6.0 <= shout_gain < 0.0
    assert whisper_gain - shout_gain >= 4.0

    whisper_pcm = decode_audio_to_pcm(postprocess_pcm_to_opus(whisper), SAMPLE_RATE)
    shout_pcm = decode_audio_to_pcm(postprocess_pcm_to_opus(shout), SAMPLE_RATE)

    whisper_db = measure_rms_dbfs(
        trim_pcm_silence_for_measurement(whisper_pcm, SAMPLE_RATE)
    )
    shout_db = measure_rms_dbfs(
        trim_pcm_silence_for_measurement(shout_pcm, SAMPLE_RATE)
    )
    assert shout_db - whisper_db >= 4.0, (
        f"loud burst only {shout_db - whisper_db:.1f} dB above quiet burst"
    )


@pytest.mark.parametrize("duration_ms", [120, 320])
def test_generate_silence_opus(duration_ms):
    audio = generate_silence_opus(duration_ms)

    assert audio[:4] == b"OggS"
    assert b"OpusHead" in audio[:256]

    decoded = decode_audio_to_pcm(audio, SAMPLE_RATE)
    duration = _seconds(decoded, SAMPLE_RATE)
    assert abs(duration - duration_ms / 1000.0) <= 0.08, (
        f"silence of {duration_ms}ms decoded as {duration:.3f}s"
    )


def test_encode_pcm_to_mp3_produces_valid_mp3():
    audio = encode_pcm_to_mp3(_sine_pcm(300, 8000))

    assert len(audio) > 100
    assert _has_mpeg_frame_sync(audio[:8192])

    decoded = decode_audio_to_pcm(audio, SAMPLE_RATE)
    assert _seconds(decoded, SAMPLE_RATE) > 0.15


# ---------------------------------------------------------------------------
# CFG selection
# ---------------------------------------------------------------------------
def test_select_cfg_plain_narration_uses_one():
    assert select_cfg_scale("", None, text="清晨，山间的雾慢慢散开。") == pytest.approx(
        1.0
    )
    assert select_cfg_scale("   ", 3.0, text="旁白") == pytest.approx(1.0)


def test_select_cfg_emotion_instruction_uses_dialogue_default():
    assert select_cfg_scale("激动地大喊", None, text="快跑！") == pytest.approx(2.5)
    assert select_cfg_scale("轻声细语", 2.8, text="晚安") == pytest.approx(2.8)


def test_select_cfg_official_vocal_tags_are_expressive():
    assert select_cfg_scale("", None, text="[笑]你好呀") == pytest.approx(2.5)
    assert select_cfg_scale("", None, text="[叹气]算了吧") == pytest.approx(2.5)


def test_select_cfg_custom_value_is_clamped():
    assert select_cfg_scale("愤怒", 4.5, text="走开") == pytest.approx(3.5)
    assert select_cfg_scale("愤怒", 9.0, text="走开") == pytest.approx(3.5)
    assert select_cfg_scale("低语", 1.2, text="嘘") == pytest.approx(1.2)
    assert select_cfg_scale("低语", 1.05, text="嘘") == pytest.approx(1.2)


# ---------------------------------------------------------------------------
# Realtime priority gate
# ---------------------------------------------------------------------------
def test_gate_blocks_background_during_realtime_hold():
    gate = RealtimePriorityGate(cooldown_sec=0.15)

    async def scenario() -> None:
        assert await gate.wait_for_idle(timeout=0.01) is True
        async with gate.hold():
            assert gate.is_realtime_active is True
            started = time.monotonic()
            idle = await gate.wait_for_idle(timeout=0.05)
            elapsed = time.monotonic() - started
            assert idle is False
            assert elapsed >= 0.04
        assert gate.is_realtime_active is False
        assert await gate.wait_for_idle(timeout=1.0) is True

    asyncio.run(scenario())


def test_gate_applies_cooldown_after_release():
    gate = RealtimePriorityGate(cooldown_sec=0.2)

    async def scenario() -> None:
        async with gate.hold():
            pass
        started = time.monotonic()
        async with gate.hold():
            pass
        assert time.monotonic() - started >= 0.15

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Fake provider and FastAPI fixtures
# ---------------------------------------------------------------------------
LOCAL_CATALOG_VOICES = [
    {
        "voice_id": "local_narrator",
        "name": "本地旁白",
        "description": "普通话男声",
        "voice_type": "personal",
        "language": "zh-CN",
    },
    {
        "voice_id": "local_child",
        "name": "中文童声",
        "description": "活泼的中文童声",
        "voice_type": "personal",
        "language": "zh",
    },
]

FAKE_SERVER_VOICES = [
    {
        "voice_id": "sys_zh_female",
        "name": "晓晓",
        "description": "普通话温柔女声",
        "voice_type": "system",
        "language": "zh-CN",
    },
    {
        "voice_id": "sys_en_male",
        "name": "Ryan",
        "description": "English male narrator",
        "voice_type": "system",
        "language": "en-US",
    },
    {
        "voice_id": "my_personal",
        "name": "我的声音",
        "description": "专属配音",
        "voice_type": "personal",
    },
]


class FakeProvider(TtsProvider):
    """Deterministic, offline provider used by the HTTP tests."""

    provider_name = "fake"

    def __init__(self) -> None:
        self.pcm_requests: list[dict] = []
        self.design_requests: list[dict] = []
        self.registered: list[dict] = []
        self.register_voice_result: dict = {"voice_id": "upstream_1"}
        self.closed = False

    async def health(self) -> dict:
        return {"status": "ok", "voices": len(FAKE_SERVER_VOICES)}

    async def list_voices(self) -> list[dict]:
        return [dict(voice) for voice in FAKE_SERVER_VOICES]

    async def synthesize_pcm(
        self,
        text: str,
        voice_id: str,
        instruction: str = "",
        cfg_scale: float | None = None,
        seed: int | None = None,
        split_chars: int = 150,
    ) -> bytes:
        self.pcm_requests.append(
            {
                "text": text,
                "voice_id": voice_id,
                "instruction": instruction,
                "cfg_scale": cfg_scale,
                "seed": seed,
                "split_chars": split_chars,
            }
        )
        return _sine_pcm(320, 9000)

    async def synthesize_design_pcm(
        self,
        text: str,
        voice_description: str,
        cfg_scale: float = 3.5,
        seed: int | None = None,
    ) -> bytes:
        self.design_requests.append(
            {
                "text": text,
                "voice_description": voice_description,
                "cfg_scale": cfg_scale,
                "seed": seed,
            }
        )
        return _sine_pcm(240, 9000)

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
        return {**self.register_voice_result, "name": name}

    async def close(self) -> None:
        self.closed = True


@pytest.fixture()
def fake_provider() -> FakeProvider:
    return FakeProvider()


@pytest.fixture()
def studio_config(tmp_path) -> StudioConfig:
    voices_dir = tmp_path / "voices"
    seed_wavs_dir = tmp_path / "seed_wavs"
    voices_dir.mkdir()
    seed_wavs_dir.mkdir()
    catalog = {"voices": [dict(voice) for voice in LOCAL_CATALOG_VOICES]}
    (voices_dir / "catalog_meta.json").write_text(
        json.dumps(catalog, ensure_ascii=False), encoding="utf-8"
    )
    return StudioConfig(
        voices_dir=str(voices_dir),
        seed_wavs_dir=str(seed_wavs_dir),
        data_dir=str(tmp_path / "data"),
    )


@pytest.fixture()
def app(studio_config, fake_provider):
    return create_app(config=studio_config, provider=fake_provider)


@pytest.fixture()
def client(app):
    with TestClient(app) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------
def test_health_is_public_even_when_token_is_set(studio_config, fake_provider):
    config = replace(studio_config, studio_token="s3cret")
    app = create_app(config=config, provider=fake_provider)

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["provider"] == "fake"
    assert body["voice_count"] >= len(FAKE_SERVER_VOICES)


# ---------------------------------------------------------------------------
# Voice catalog merging
# ---------------------------------------------------------------------------
def test_voices_search_putonghua_returns_merged_chinese_catalog(client):
    response = client.get("/v1/voices", params={"search": "普通话"})

    assert response.status_code == 200
    ids = {voice["voice_id"] for voice in response.json()["voices"]}
    assert ids == {
        "local_narrator",
        "local_child",
        "sys_zh_female",
        "my_personal",
    }
    assert "sys_en_male" not in ids


def test_voices_search_zhongwen_returns_merged_chinese_catalog(client):
    response = client.get("/v1/voices", params={"search": "中文"})

    assert response.status_code == 200
    ids = {voice["voice_id"] for voice in response.json()["voices"]}
    assert ids == {
        "local_narrator",
        "local_child",
        "sys_zh_female",
        "my_personal",
    }
    assert "sys_en_male" not in ids


def test_voices_voice_type_personal(client):
    response = client.get("/v1/voices", params={"voice_type": "personal"})

    assert response.status_code == 200
    ids = {voice["voice_id"] for voice in response.json()["voices"]}
    assert ids == {"local_narrator", "local_child", "my_personal"}


# ---------------------------------------------------------------------------
# Speech streaming
# ---------------------------------------------------------------------------
def test_text_to_speech_stream_opus(client, fake_provider):
    response = client.post(
        "/v1/text-to-speech/local_narrator/stream",
        params={"output_format": "opus"},
        json={"text": "你好，世界。", "voice_settings": {"guidance_scale": 2.0}},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "audio/ogg"
    assert response.content[:4] == b"OggS"
    assert b"OpusHead" in response.content[:256]
    assert fake_provider.pcm_requests[-1]["voice_id"] == "local_narrator"


def test_text_to_speech_stream_mp3(client):
    response = client.post(
        "/v1/text-to-speech/local_narrator/stream",
        params={"output_format": "mp3"},
        json={"text": "你好，世界。"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "audio/mpeg"
    assert len(response.content) > 100
    assert _has_mpeg_frame_sync(response.content[:8192])


# ---------------------------------------------------------------------------
# Voice design preview + save
# ---------------------------------------------------------------------------
def test_design_preview_stream_and_save(client, fake_provider, studio_config):
    response = client.post(
        "/v1/voice-previews/design/stream",
        json={
            "voice_description": "温柔的中文女声",
            "text": "你好，这是声音设计预览。",
            "guidance_scale": 3.0,
            "seed": 123,
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "audio/wav"
    assert response.content[:4] == b"RIFF"
    generated_id = response.headers["generated-voice-id"]
    assert generated_id.startswith("preview_")
    assert fake_provider.design_requests[-1]["voice_description"] == "温柔的中文女声"

    save = client.post(
        f"/v1/voice-previews/{generated_id}/save",
        json={"name": "温柔女声", "description": "来自预览"},
    )

    assert save.status_code == 200
    body = save.json()
    assert body["voice_id"] == "upstream_1"
    assert fake_provider.registered[-1]["name"] == "温柔女声"
    assert fake_provider.registered[-1]["ref_text"] == "你好，这是声音设计预览。"
    assert fake_provider.registered[-1]["ref_audio_wav"][:4] == b"RIFF"

    catalog_path = studio_config.resolved_voices_dir() / "catalog_meta.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    saved = {entry["voice_id"]: entry for entry in catalog["voices"]}
    assert body["voice_id"] in saved
    assert saved[body["voice_id"]]["preview_id"] == generated_id


# ---------------------------------------------------------------------------
# One-shot voice baking
# ---------------------------------------------------------------------------
def test_bake_preview_only_returns_wav_without_registering(client, fake_provider):
    response = client.post(
        "/api/studio/voices/bake",
        json={
            "name": "试听音色",
            "description": "低沉男声",
            "sample_text": "这是样音。",
            "save": False,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["saved"] is False
    assert body["preview_id"].startswith("preview_")

    wav = base64.b64decode(body["audio_base64"])
    assert wav[:4] == b"RIFF"
    assert fake_provider.registered == []


def test_bake_and_save_registers_and_persists_voice(client, fake_provider, studio_config):
    response = client.post(
        "/api/studio/voices/bake",
        json={
            "voice_id": "char_baked01",
            "name": "烘焙音色",
            "description": "低沉的中文男声",
            "sample_text": "这是样音。",
            "gender": "M",
            "age": "adult",
            "cfg_scale": 3.0,
            "seed": 7,
            "save": True,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["saved"] is True
    assert body["voice_id"] == "upstream_1"
    assert fake_provider.registered[-1]["name"] == "烘焙音色"
    assert fake_provider.registered[-1]["metadata"]["voice_type"] == "personal"

    catalog_path = studio_config.resolved_voices_dir() / "catalog_meta.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    saved = {entry["voice_id"]: entry for entry in catalog["voices"]}
    assert "upstream_1" in saved
    assert saved["upstream_1"]["preview_id"] == body["preview_id"]
    assert saved["upstream_1"]["voice_type"] == "personal"


def test_bake_falls_back_to_requested_id_when_upstream_empty(
    client, fake_provider, studio_config
):
    fake_provider.register_voice_result = {"voice_id": ""}

    response = client.post(
        "/api/studio/voices/bake",
        json={
            "voice_id": "char_requested01",
            "name": "回退音色",
            "description": "上游未返回音色 id",
            "sample_text": "这是样音。",
            "save": True,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["saved"] is True
    assert body["voice_id"] == "char_requested01"

    catalog_path = studio_config.resolved_voices_dir() / "catalog_meta.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    saved = {entry["voice_id"]: entry for entry in catalog["voices"]}
    assert "char_requested01" in saved


# ---------------------------------------------------------------------------
# Optional studio token authentication
# ---------------------------------------------------------------------------
def test_studio_token_auth_accepts_both_headers(studio_config, fake_provider):
    config = replace(studio_config, studio_token="s3cret")
    app = create_app(config=config, provider=fake_provider)

    with TestClient(app) as client:
        assert client.get("/v1/voices").status_code == 401
        assert (
            client.get("/v1/voices", headers={"X-Studio-Token": "wrong"}).status_code
            == 401
        )
        assert (
            client.get("/v1/voices", headers={"X-Studio-Token": "s3cret"}).status_code
            == 200
        )
        assert (
            client.get("/v1/voices", headers={"xi-api-key": "s3cret"}).status_code
            == 200
        )
        assert client.get("/health").status_code == 200
