"""Phase 2 backend tests: transcoding, reference inspection, ASR and playground."""

from __future__ import annotations

import base64
import io
import math
import secrets
import struct
import sys
import types
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import StudioConfig
from app.main import create_app
from app.pipeline import quality_gate
from app.pipeline.audio_post import (
    SAMPLE_RATE,
    concatenate_pcm_with_pauses,
    encode_pcm_to_format,
    inspect_reference_audio,
    pcm_to_wav_bytes,
    transcode_and_trim_to_wav,
)

DESKTOP_SECRET = "phase2-desktop-secret"


def _sine_pcm(
    duration_sec: float,
    amplitude: int = 8000,
    frequency: float = 440.0,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    count = max(1, int(round(duration_sec * sample_rate)))
    samples = [
        int(amplitude * math.sin(2.0 * math.pi * frequency * index / sample_rate))
        for index in range(count)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


def _silence_pcm(duration_sec: float, sample_rate: int = SAMPLE_RATE) -> bytes:
    return b"\x00\x00" * max(0, int(round(duration_sec * sample_rate)))


def _wav(
    duration_sec: float,
    amplitude: int = 8000,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    return pcm_to_wav_bytes(
        _sine_pcm(duration_sec, amplitude=amplitude, sample_rate=sample_rate),
        sample_rate,
    )


class _FakeSegment:
    def __init__(self, text: str) -> None:
        self.text = text


class _FakeWhisperModel:
    def __init__(
        self,
        model_name: str,
        device: str = "cpu",
        compute_type: str = "int8",
        cpu_threads: int = 4,
    ) -> None:
        self.model_name = model_name
        self.device = device
        self.compute_type = compute_type
        self.cpu_threads = cpu_threads

    def transcribe(self, source: str):
        assert Path(source).suffix == ".wav"
        return [_FakeSegment("识别结果")], None


class _FakeProvider:
    provider_name = "fake"

    def __init__(self) -> None:
        self.synth_calls: list[dict] = []
        self.registered: list[dict] = []

    async def health(self) -> dict[str, str]:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict]:
        return []

    async def close(self) -> None:
        return None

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
        duration = max(0.2, len(text) * 0.05)
        return _sine_pcm(duration, amplitude=6000)

    async def synthesize_design_pcm(self, *args, **kwargs) -> bytes:  # pragma: no cover
        return b""

    async def register_voice(
        self,
        name: str,
        ref_audio_wav: bytes,
        ref_text: str,
        description: str = "",
        metadata: dict | None = None,
    ) -> dict:
        self.registered.append(
            {
                "name": name,
                "ref_audio_wav": ref_audio_wav,
                "ref_text": ref_text,
                "metadata": dict(metadata or {}),
            }
        )
        return {
            "voice_id": str(
                (metadata or {}).get("voice_id") or f"upstream_{len(self.registered)}"
            ),
            "name": name,
        }


@pytest.fixture()
def env(tmp_path: Path) -> SimpleNamespace:
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seeds"),
    )
    provider = _FakeProvider()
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
        voice_store=app.state.voice_store,
        headers={"X-Desktop-Secret": DESKTOP_SECRET},
    )


# ---------------------------------------------------------------------------
# A. audio_post helpers
# ---------------------------------------------------------------------------
def test_transcode_and_trim_to_wav_precision() -> None:
    source = _wav(2.0)
    wav_bytes, original_sec, trimmed_sec = transcode_and_trim_to_wav(
        source, start_sec=0.5, end_sec=1.25
    )

    assert original_sec == pytest.approx(2.0, abs=0.01)
    assert trimmed_sec == pytest.approx(0.75, abs=0.01)
    with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
        assert reader.getnchannels() == 1
        assert reader.getframerate() == SAMPLE_RATE
        assert reader.getsampwidth() == 2
        duration = reader.getnframes() / reader.getframerate()
    assert duration == pytest.approx(0.75, abs=0.01)

    head_only, _original, head_sec = transcode_and_trim_to_wav(
        source, end_sec=1.0
    )
    assert head_sec == pytest.approx(1.0, abs=0.01)
    assert head_only[:4] == b"RIFF"


def test_transcode_and_trim_to_wav_rejects_invalid_input() -> None:
    with pytest.raises(ValueError):
        transcode_and_trim_to_wav(b"")
    with pytest.raises(ValueError):
        transcode_and_trim_to_wav(b"not audio at all")
    with pytest.raises(ValueError):
        transcode_and_trim_to_wav(_wav(1.0), start_sec=-0.1)
    with pytest.raises(ValueError):
        transcode_and_trim_to_wav(_wav(1.0), start_sec=0.5, end_sec=0.5)
    with pytest.raises(ValueError):
        transcode_and_trim_to_wav(_wav(1.0), start_sec=2.0)


def test_inspect_reference_audio_metrics_and_verdicts() -> None:
    good = inspect_reference_audio(_wav(6.0, amplitude=8000))
    assert good["sampleRate"] == SAMPLE_RATE
    assert good["channels"] == 1
    assert good["verdict"] == "good"
    assert good["issues"] == []
    assert good["clippingRatio"] == 0.0
    assert good["silenceRatio"] == pytest.approx(0.0, abs=0.01)
    expected_rms = 20.0 * math.log10((8000 / math.sqrt(2)) / 32768.0)
    assert good["rmsDb"] == pytest.approx(expected_rms, abs=0.2)
    assert good["peakDb"] == pytest.approx(
        20.0 * math.log10(8000 / 32768.0), abs=0.2
    )

    warn = inspect_reference_audio(_wav(4.0))
    assert warn["verdict"] == "warn"
    assert "duration_below_5s" in warn["issues"]

    bad = inspect_reference_audio(_wav(2.0))
    assert bad["verdict"] == "bad"
    assert "duration_below_3s" in bad["issues"]

    clipped = inspect_reference_audio(_wav(6.0, amplitude=32767))
    assert clipped["clippingRatio"] > 0.01
    assert clipped["verdict"] == "bad"
    assert "severe_clipping" in clipped["issues"]

    quiet = inspect_reference_audio(_wav(6.0, amplitude=30))
    assert quiet["rmsDb"] < -38.0
    assert quiet["verdict"] == "bad"
    assert "loudness_too_low" in quiet["issues"]

    silent = _silence_pcm(4.0) + _sine_pcm(2.0)
    mostly_silent = inspect_reference_audio(pcm_to_wav_bytes(silent))
    assert mostly_silent["silenceRatio"] > 0.55
    assert mostly_silent["verdict"] == "warn"
    assert "silence_ratio_high" in mostly_silent["issues"]

    with pytest.raises(ValueError):
        inspect_reference_audio(b"")
    with pytest.raises(ValueError):
        inspect_reference_audio(b"RIFF not really a wav")


def test_concatenate_pcm_with_pauses_uses_exact_frames() -> None:
    first = b"\x01\x00" * 100
    second = b"\x02\x00" * 50
    combined = concatenate_pcm_with_pauses(
        [(first, 100), (second, 250)], sample_rate=1000
    )

    assert len(combined) == (100 + 100 + 50 + 250) * 2
    assert combined[200:400] == b"\x00\x00" * 100
    assert combined[:200] == first
    assert combined[400:500] == second
    assert combined[-500:] == b"\x00\x00" * 250


def test_encode_pcm_to_format_wav_and_invalid() -> None:
    encoded, mime = encode_pcm_to_format(_sine_pcm(0.2), fmt="wav")
    assert mime == "audio/wav"
    assert encoded[:4] == b"RIFF"
    with wave.open(io.BytesIO(encoded), "rb") as reader:
        assert reader.getframerate() == SAMPLE_RATE
        assert reader.getnchannels() == 1

    for bad_fmt in ("flac", "aac", ""):
        with pytest.raises(ValueError):
            encode_pcm_to_format(_sine_pcm(0.2), fmt=bad_fmt)


# ---------------------------------------------------------------------------
# C. clone inspect / transcribe endpoints
# ---------------------------------------------------------------------------
def test_clone_inspect_get_wav_and_transcribe(env: SimpleNamespace, monkeypatch) -> None:
    wav_bytes = _wav(6.0)
    with TestClient(env.app) as client:
        inspect_resp = client.post(
            "/api/desktop/voices/clone/inspect",
            headers=env.headers,
            files={"file": ("ref.wav", wav_bytes, "audio/wav")},
        )
        assert inspect_resp.status_code == 200, inspect_resp.text
        body = inspect_resp.json()
        assert body["inspectId"].startswith("insp_")
        assert len(body["inspectId"]) == len("insp_") + 12
        assert body["originalDurationSec"] == pytest.approx(6.0, abs=0.01)
        assert body["trimmedDurationSec"] == pytest.approx(6.0, abs=0.01)
        assert body["sampleRate"] == SAMPLE_RATE
        assert body["channels"] == 1
        assert body["verdict"] == "good"
        assert body["issues"] == []
        assert body["audioUrl"] == (
            f"/api/desktop/voices/clone/inspect/{body['inspectId']}.wav"
        )

        stored = env.voice_store.seed_wavs_dir / f"{body['inspectId']}.wav"
        assert stored.is_file()

        audio_resp = client.get(body["audioUrl"], headers=env.headers)
        assert audio_resp.status_code == 200
        assert audio_resp.headers["content-type"].startswith("audio/wav")
        assert audio_resp.content[:4] == b"RIFF"

        invalid = client.get(
            "/api/desktop/voices/clone/inspect/not-an-inspect-id.wav",
            headers=env.headers,
        )
        assert invalid.status_code == 400
        traversal = client.get(
            "/api/desktop/voices/clone/inspect/%2e%2e%2fevil.wav",
            headers=env.headers,
        )
        assert traversal.status_code == 400

        missing = client.get(
            f"/api/desktop/voices/clone/inspect/insp_{'a' * 12}.wav",
            headers=env.headers,
        )
        assert missing.status_code == 404

        # JSON filePath form with an explicit trim range.
        source_path = env.tmp_path / "source.wav"
        source_path.write_bytes(_wav(6.0))
        trimmed_resp = client.post(
            "/api/desktop/voices/clone/inspect",
            headers=env.headers,
            json={
                "filePath": str(source_path),
                "startSec": 1.0,
                "endSec": 4.0,
            },
        )
        assert trimmed_resp.status_code == 200, trimmed_resp.text
        trimmed_body = trimmed_resp.json()
        assert trimmed_body["originalDurationSec"] == pytest.approx(6.0, abs=0.01)
        assert trimmed_body["trimmedDurationSec"] == pytest.approx(3.0, abs=0.01)

        empty_path = env.tmp_path / "empty.wav"
        empty_path.write_bytes(b"")
        empty_resp = client.post(
            "/api/desktop/voices/clone/inspect",
            headers=env.headers,
            json={"filePath": str(empty_path)},
        )
        assert empty_resp.status_code == 400

        # Successful ASR path: a fake faster-whisper module fills the cache.
        fake_module = types.ModuleType("faster_whisper")
        fake_module.WhisperModel = _FakeWhisperModel  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "faster_whisper", fake_module)
        monkeypatch.setattr(quality_gate, "_WHISPER_MODELS", {})
        transcribe_resp = client.post(
            "/api/desktop/voices/clone/transcribe",
            headers=env.headers,
            json={"inspectId": body["inspectId"]},
        )
        assert transcribe_resp.status_code == 200, transcribe_resp.text
        assert transcribe_resp.json() == {
            "text": "识别结果",
            "model": env.config.asr_check_model,
        }

        bad_id_resp = client.post(
            "/api/desktop/voices/clone/transcribe",
            headers=env.headers,
            json={"inspectId": "../evil"},
        )
        assert bad_id_resp.status_code == 400

        missing_resp = client.post(
            "/api/desktop/voices/clone/transcribe",
            headers=env.headers,
            json={"inspectId": f"insp_{'b' * 12}"},
        )
        assert missing_resp.status_code == 404


def test_clone_transcribe_returns_501_without_faster_whisper(
    env: SimpleNamespace, monkeypatch
) -> None:
    inspect_id = f"insp_{secrets.token_hex(6)}"
    env.voice_store.seed_wavs_dir.mkdir(parents=True, exist_ok=True)
    (env.voice_store.seed_wavs_dir / f"{inspect_id}.wav").write_bytes(_wav(3.0))

    monkeypatch.setattr(quality_gate, "_WHISPER_MODELS", {})
    monkeypatch.setitem(sys.modules, "faster_whisper", None)

    with TestClient(env.app) as client:
        resp = client.post(
            "/api/desktop/voices/clone/transcribe",
            headers=env.headers,
            json={"inspectId": inspect_id},
        )
    assert resp.status_code == 501


def test_clone_accepts_inspect_id(env: SimpleNamespace) -> None:
    inspect_id = f"insp_{secrets.token_hex(6)}"
    env.voice_store.seed_wavs_dir.mkdir(parents=True, exist_ok=True)
    (env.voice_store.seed_wavs_dir / f"{inspect_id}.wav").write_bytes(_wav(5.0))

    with TestClient(env.app) as client:
        resp = client.post(
            "/api/desktop/voices/clone",
            headers=env.headers,
            json={
                "inspectId": inspect_id,
                "name": "体检克隆",
                "refText": "参考文本",
                "voiceId": "phase2_voice",
            },
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["voice_id"] == "phase2_voice"
    assert len(env.provider.registered) == 1
    registered_wav = env.provider.registered[0]["ref_audio_wav"]
    assert registered_wav[:4] == b"RIFF"
    with wave.open(io.BytesIO(registered_wav), "rb") as reader:
        assert reader.getframerate() == SAMPLE_RATE
        assert reader.getnchannels() == 1


# ---------------------------------------------------------------------------
# C. playground endpoints
# ---------------------------------------------------------------------------
def test_playground_synthesize_formats_and_validation(env: SimpleNamespace) -> None:
    expected_magic = {
        "opus": b"OggS",
        "mp3": b"ID3",
        "wav": b"RIFF",
    }
    expected_mime = {
        "opus": "audio/ogg",
        "mp3": "audio/mpeg",
        "wav": "audio/wav",
    }

    with TestClient(env.app) as client:
        for fmt, magic in expected_magic.items():
            resp = client.post(
                "/api/desktop/playground/synthesize",
                headers=env.headers,
                json={
                    "voiceId": "narrator_demo",
                    "text": "你好，演播室。",
                    "instruction": "平静",
                    "cfgScale": 2.5,
                    "seed": 7,
                    "format": fmt,
                },
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["mimeType"] == expected_mime[fmt]
            assert body["durationMs"] > 0
            assert body["seed"] == 7
            assert body["cfgScale"] == 2.5
            raw = base64.b64decode(body["audioBase64"])
            if fmt == "mp3":
                assert raw[:3] == b"ID3" or raw[0:1] == b"\xff"
            else:
                assert raw.startswith(magic)

        assert len(env.provider.synth_calls) == 3
        assert env.provider.synth_calls[0]["instruction"] == "平静"
        assert env.provider.synth_calls[0]["seed"] == 7
        assert env.provider.synth_calls[0]["cfg_scale"] == 2.5

        bad_voice = client.post(
            "/api/desktop/playground/synthesize",
            headers=env.headers,
            json={"voiceId": "../evil", "text": "你好"},
        )
        assert bad_voice.status_code == 400

        empty_text = client.post(
            "/api/desktop/playground/synthesize",
            headers=env.headers,
            json={"voiceId": "narrator_demo", "text": "   "},
        )
        assert empty_text.status_code == 400

        bad_cfg = client.post(
            "/api/desktop/playground/synthesize",
            headers=env.headers,
            json={
                "voiceId": "narrator_demo",
                "text": "你好",
                "cfgScale": 5.0,
            },
        )
        assert bad_cfg.status_code == 400

        bad_format = client.post(
            "/api/desktop/playground/synthesize",
            headers=env.headers,
            json={
                "voiceId": "narrator_demo",
                "text": "你好",
                "format": "flac",
            },
        )
        assert bad_format.status_code == 400

        bad_seed = client.post(
            "/api/desktop/playground/synthesize",
            headers=env.headers,
            json={"voiceId": "narrator_demo", "text": "你好", "seed": "abc"},
        )
        assert bad_seed.status_code == 400


def test_playground_dialogue_line_timings_and_validation(env: SimpleNamespace) -> None:
    with TestClient(env.app) as client:
        resp = client.post(
            "/api/desktop/playground/dialogue",
            headers=env.headers,
            json={
                "format": "wav",
                "lines": [
                    {
                        "voiceId": "narrator_demo",
                        "speaker": "旁白",
                        "text": "第一句",
                        "pauseAfterMs": 0,
                    },
                    {
                        "voiceId": "narrator_demo",
                        "speaker": "角色",
                        "text": "第二句",
                        "instruction": "兴奋",
                        "cfgScale": 3.0,
                        "seed": 9,
                        "pauseAfterMs": 500,
                    },
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["mimeType"] == "audio/wav"
        assert base64.b64decode(body["audioBase64"])[:4] == b"RIFF"
        timings = body["lineTimings"]
        assert len(timings) == 2
        assert [item["index"] for item in timings] == [0, 1]
        assert timings[0]["startMs"] == 0
        assert timings[0]["durationMs"] > 0
        assert timings[1]["startMs"] == timings[0]["durationMs"]
        assert timings[1]["pauseAfterMs"] == 500
        # Two 200 ms lines plus a 500 ms pause after the second line.
        assert body["totalDurationMs"] == pytest.approx(
            timings[0]["durationMs"] + timings[1]["durationMs"] + 500, abs=2
        )
        assert len(env.provider.synth_calls) == 2
        assert env.provider.synth_calls[1]["cfg_scale"] == 3.0

        too_many = [
            {"voiceId": "narrator_demo", "text": f"第{index}句"}
            for index in range(31)
        ]
        too_many_resp = client.post(
            "/api/desktop/playground/dialogue",
            headers=env.headers,
            json={"lines": too_many},
        )
        assert too_many_resp.status_code == 400

        empty_lines = client.post(
            "/api/desktop/playground/dialogue",
            headers=env.headers,
            json={"lines": []},
        )
        assert empty_lines.status_code == 400

        bad_pause = client.post(
            "/api/desktop/playground/dialogue",
            headers=env.headers,
            json={
                "lines": [
                    {
                        "voiceId": "narrator_demo",
                        "text": "你好",
                        "pauseAfterMs": 4000,
                    }
                ]
            },
        )
        assert bad_pause.status_code == 400

        bad_cfg = client.post(
            "/api/desktop/playground/dialogue",
            headers=env.headers,
            json={
                "lines": [
                    {
                        "voiceId": "narrator_demo",
                        "text": "你好",
                        "cfgScale": 0.5,
                    }
                ]
            },
        )
        assert bad_cfg.status_code == 400
