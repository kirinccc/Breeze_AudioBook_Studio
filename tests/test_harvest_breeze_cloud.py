"""Offline tests for Breeze Blue cloud harvesting and the shared QC module."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import numpy as np
import pytest

from app.pipeline import audio_post
from scripts import harvest_breeze_cloud_voices as harvest
from scripts import voice_qc as qc

PRESETS = Path(__file__).resolve().parents[1] / "scripts" / "voice_factory_presets" / "breeze_cloud_curated.json"


def _sine(freq: float, duration: float = 6.0, amplitude: int = 8000) -> bytes:
    timeline = np.arange(int(duration * 24000)) / 24000.0
    return (amplitude * np.sin(2 * np.pi * freq * timeline)).astype("<i2").tobytes()


def test_f0_and_gender_age_gate() -> None:
    assert qc.estimate_f0_median_hz(_sine(120, 2.0)) == pytest.approx(120.0, rel=0.03)
    assert qc.estimate_f0_median_hz(_sine(240, 2.0)) == pytest.approx(240.0, rel=0.03)
    assert qc.check_gender_age_f0(120.0, "M", "adult")[0]
    assert qc.check_gender_age_f0(240.0, "F", "adult")[0]
    assert not qc.check_gender_age_f0(240.0, "M", "adult")[0]
    assert not qc.check_gender_age_f0(0.0, "M", "adult")[0]


def test_fingerprint_and_duplicate_detection() -> None:
    male_a = qc.compute_voice_fingerprint(_sine(120, 2.0))
    male_b = qc.compute_voice_fingerprint(_sine(120, 2.0))
    female = qc.compute_voice_fingerprint(_sine(240, 2.0))
    assert len(male_a) == 30
    assert qc.compute_voice_fingerprint(b"\x00\x00" * 48000) == [0.0] * 30
    pairs = qc.find_duplicate_pairs({"a": male_a, "b": male_b}, {"a": "M", "b": "M"})
    assert pairs and pairs[0]["similarity"] >= 0.99
    assert not qc.find_duplicate_pairs({"a": male_a, "f": female}, {"a": "M", "f": "F"})
    assert not qc.find_duplicate_pairs({"a": male_a, "f": female}, {"a": "M", "f": "M"})


def test_estimate_breeze_credits() -> None:
    assert harvest.estimate_breeze_credits([]) == 0.0
    assert harvest.estimate_breeze_credits(["hello"]) == pytest.approx(0.5)
    assert harvest.estimate_breeze_credits(["你好"]) == pytest.approx(0.4)
    assert harvest.estimate_breeze_credits(["a你"]) == pytest.approx(0.3)
    assert harvest.estimate_breeze_credits(["汉" * 10]) == pytest.approx(2.0)


def test_load_curated_entries_accepts_all_90() -> None:
    entries = harvest.load_curated_entries(PRESETS)
    assert len(entries) == 90
    assert len({entry["voice_id"] for entry in entries}) == 90
    assert all(entry["origin_type"] == "cloud_breeze_seed" for entry in entries)


def test_dry_run_requires_no_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.delenv("BREEZE_CLOUD_API_KEY", raising=False)
    code = harvest.main(["--dry-run", "--presets", str(PRESETS), "--output-dir", str(tmp_path / "out")])
    captured = capsys.readouterr()
    assert code == 0
    assert "共 90 条" in captured.out and "credits" in captured.out
    assert not (tmp_path / "out").exists()


def test_full_harvest_register_verify_and_qc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    secret = "sk-test-secret-123"
    voice_id = "reg_bc_narr_m_adult_7rt4p3juqf"
    pcm = _sine(120, 6.0)
    calls: list[tuple[str, dict]] = []

    class Response:
        def __init__(self, content: bytes) -> None: self.content = content
        def raise_for_status(self) -> None: return None

    class Client:
        def __init__(self, *args: object, **kwargs: object) -> None: pass
        async def __aenter__(self): return self
        async def __aexit__(self, *exc: object) -> bool: return False
        async def post(self, url: str, **kwargs: object) -> Response:
            calls.append((str(url), kwargs))
            return Response(b"ID3fake-cloud-mp3" if "text-to-speech" in str(url) else pcm)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(audio_post, "decode_audio_to_pcm", lambda *args, **kwargs: pcm)
    monkeypatch.setattr(audio_post, "preprocess_pcm_in_memory", lambda value, *args, **kwargs: value)
    monkeypatch.setattr(audio_post, "postprocess_pcm_to_opus", lambda *args, **kwargs: b"OggS-fake-opus")

    async def fake_register(entry: dict, wav: bytes, **kwargs: object) -> dict:
        assert wav.startswith(b"RIFF")
        return {"voice_id": entry["voice_id"]}

    async def fake_collect(payload: dict, target_id: str, *, voices_dir: Path, timeout: float = 20.0) -> Path:
        path = Path(voices_dir) / f"{target_id}.breeze"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"BREEZE-DATA")
        return path

    monkeypatch.setattr(harvest, "register_voice_with_breeze_server", fake_register)
    monkeypatch.setattr(harvest, "collect_breeze_file", fake_collect)

    output_dir, voices_dir = tmp_path / "out", tmp_path / "voices"
    code = harvest.main([
        "--presets", str(PRESETS), "--output-dir", str(output_dir), "--voices-dir", str(voices_dir),
        "--only", voice_id, "--api-key", secret, "--install-local",
    ])
    captured = capsys.readouterr()
    assert code == 0
    assert (output_dir / "breeze" / f"{voice_id}.breeze").read_bytes() == b"BREEZE-DATA"
    assert (output_dir / "samples" / f"{voice_id}.opus").read_bytes() == b"OggS-fake-opus"
    assert (output_dir / "verify_wavs" / f"{voice_id}.wav").read_bytes().startswith(b"RIFF")
    meta = json.loads((output_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["voices"][0]["status"] == "pass"
    report = json.loads((output_dir / "qc_report.json").read_text(encoding="utf-8"))
    assert report["duplicate_pairs"] == []
    local_calls = [kwargs["json"] for url, kwargs in calls if url.endswith("/v1/audio/speech")]
    assert local_calls and local_calls[0]["voice"] == voice_id and local_calls[0]["cfg_scale"] == 1.0
    assert local_calls[0]["response_format"] == "pcm"
    catalog = json.loads((voices_dir / "catalog_meta.json").read_text(encoding="utf-8"))["voices"]
    installed = next(item for item in catalog if item["voice_id"] == voice_id)
    assert installed["source"] == "registry" and installed["origin_type"] == "cloud_breeze_seed"
    combined = b"".join(path.read_bytes() for path in output_dir.rglob("*") if path.is_file())
    assert secret.encode() not in combined and secret not in captured.out + captured.err
