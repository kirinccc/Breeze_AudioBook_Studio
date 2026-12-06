"""Offline tests for the Batch 4 voice factory scripts.

Covers the preset matrices, the pure acoustic screening helpers, the
blind-review HTML and the static registry publisher.  Every test is fully
offline: no network call or real ``breeze-server`` is involved.
"""

from __future__ import annotations

import array
import hashlib
import json
import sys
from pathlib import Path

import pytest

from app.store.voice_store import VoiceStore
from scripts import harvest_neural_voices as harvest
from scripts import publish_voice_registry as publisher
from scripts import refine_voice_design as refine

PRESETS_DIR = Path(__file__).resolve().parents[1] / "scripts" / "voice_factory_presets"
SKELETONS_PATH = PRESETS_DIR / "neural_skeletons.json"
PERSONAS_PATH = PRESETS_DIR / "design_personas.json"

REQUIRED_TAG_FIELDS = ("gender", "age", "timbre_tags", "persona_tags", "genres")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _load_matrix(path: Path) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        payload = payload.get("voices") or payload.get("skeletons") or []
    assert isinstance(payload, list)
    return payload


def _pcm(
    duration_sec: float,
    *,
    amplitude: int = 8000,
    silent_fraction: float = 0.0,
    sample_rate: int = 24000,
) -> bytes:
    """Build mono signed 16-bit little-endian PCM with an optional silent head."""
    total = int(duration_sec * sample_rate)
    silent = int(total * silent_fraction)
    samples = array.array("h", [0] * total)
    for index in range(silent, total):
        samples[index] = amplitude
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def _metrics(pcm: bytes, text: str) -> dict:
    return refine.analyze_pcm_metrics(pcm, text, 24000)


def _voice_entry(voice_id: str, *, origin_type: str = "neural_seed") -> dict:
    return {
        "voice_id": voice_id,
        "name": f"测试音色 {voice_id}",
        "description": "用于离线单测的合成音色条目。",
        "gender": "M" if voice_id.startswith("neural") else "F",
        "age": "youth",
        "category": "narrator",
        "language": "zh",
        "is_narrator": True,
        "timbre_tags": ["清晰", "自然"],
        "persona_tags": ["沉稳", "克制"],
        "genres": ["都市", "悬疑"],
        "pack_name": "narrator_core",
        "pack_ids": ["core_starter", "narrator_core"],
        "origin_type": origin_type,
        "sample_text": "清晨的阳光落在安静的街道上，行人沿着树荫慢慢走过路口。",
    }


def _write_track(root: Path, entries: list[dict]) -> dict[str, tuple[bytes, bytes]]:
    (root / "breeze").mkdir(parents=True)
    (root / "samples").mkdir(parents=True)
    artifacts: dict[str, tuple[bytes, bytes]] = {}
    for index, entry in enumerate(entries):
        voice_id = entry["voice_id"]
        breeze = (f"BREEZE:{voice_id}:{index}\n".encode("utf-8")) * 3
        sample = f"OPUS:{voice_id}:{index}\n".encode("utf-8") * 2
        (root / "breeze" / f"{voice_id}.breeze").write_bytes(breeze)
        (root / "samples" / f"{voice_id}.opus").write_bytes(sample)
        artifacts[voice_id] = (breeze, sample)
    (root / "meta.json").write_text(
        json.dumps({"schema_version": 1, "voices": entries}, ensure_ascii=False),
        encoding="utf-8",
    )
    return artifacts


# ---------------------------------------------------------------------------
# Preset matrices
# ---------------------------------------------------------------------------
def test_neural_skeletons_presets_are_valid() -> None:
    entries = _load_matrix(SKELETONS_PATH)
    assert 30 <= len(entries) <= 45

    seen: set[str] = set()
    for entry in entries:
        voice_id = str(entry.get("voice_id") or "")
        assert VoiceStore.is_safe_voice_id(voice_id)
        assert voice_id not in seen
        seen.add(voice_id)

        for field in REQUIRED_TAG_FIELDS:
            value = entry.get(field)
            if field in ("timbre_tags", "persona_tags", "genres"):
                assert isinstance(value, list) and value
                assert all(str(tag).strip() for tag in value)
            else:
                assert str(value or "").strip()

        assert entry["gender"] in {"M", "F", "U"}
        assert entry["origin_type"] == "neural_seed"
        assert entry["pack_name"] in entry["pack_ids"]

        offset = harvest.parse_pitch(entry["pitch"])
        assert -6 <= offset <= 6

    # The production validator must accept the shipped matrix as-is.
    assert len(harvest.load_skeletons(SKELETONS_PATH)) == len(entries)


def test_design_personas_presets_are_valid() -> None:
    entries = _load_matrix(PERSONAS_PATH)
    assert 160 <= len(entries) <= 185

    seen: set[str] = set()
    for entry in entries:
        voice_id = str(entry.get("voice_id") or "")
        assert VoiceStore.is_safe_voice_id(voice_id)
        assert voice_id not in seen
        seen.add(voice_id)

        for field in REQUIRED_TAG_FIELDS:
            value = entry.get(field)
            if field in ("timbre_tags", "persona_tags", "genres"):
                assert isinstance(value, list) and value
                assert all(str(tag).strip() for tag in value)
            else:
                assert str(value or "").strip()

        assert entry["gender"] in {"M", "F", "U"}
        assert entry["origin_type"] == "design_curated"
        assert entry["pack_name"] in entry["pack_ids"]
        if "pitch" in entry:
            assert -6 <= harvest.parse_pitch(entry["pitch"]) <= 6

    assert len(refine.load_personas(PERSONAS_PATH)) == len(entries)


# ---------------------------------------------------------------------------
# Acoustic screening
# ---------------------------------------------------------------------------
def test_analyze_pcm_metrics_normal_audio() -> None:
    text = "清晨的阳光落在安静的街道上行人沿着树荫慢慢走过路口远处传来鸟鸣"  # 30 chars
    metrics = refine.analyze_pcm_metrics(_pcm(6.0), text, 24000)

    assert metrics["valid"] is True
    assert metrics["duration_sec"] == pytest.approx(6.0, abs=0.01)
    assert metrics["cps"] == pytest.approx(
        refine.effective_char_count(text) / 6.0, abs=0.05
    )
    assert metrics["silence_ratio"] < 0.05
    assert metrics["peak_clipping"] == 0.0


def test_score_and_filter_rejects_bad_audio() -> None:
    text = "清晨的阳光落在安静的街道上行人沿着树荫慢慢走过路口远处传来鸟鸣"  # 30 chars
    candidates = [
        {"voice_id": "normal", "metrics": _metrics(_pcm(6.0), text)},
        {"voice_id": "too_fast", "metrics": _metrics(_pcm(4.2), text)},
        {"voice_id": "too_slow", "metrics": _metrics(_pcm(11.5), text)},
        {"voice_id": "too_silent", "metrics": _metrics(_pcm(6.0, silent_fraction=0.55), text)},
        {"voice_id": "too_short", "metrics": _metrics(_pcm(3.0), text)},
        {"voice_id": "too_long", "metrics": _metrics(_pcm(13.0), text)},
        {"voice_id": "clipped", "metrics": _metrics(_pcm(6.0, amplitude=32767), text)},
    ]

    result = refine.score_and_filter_candidates(candidates)
    kept_ids = [item["voice_id"] for item in result["kept"]]
    rejected_ids = {item["voice_id"] for item in result["rejected"]}

    assert kept_ids == ["normal"]
    assert rejected_ids == {
        "too_fast",
        "too_slow",
        "too_silent",
        "too_short",
        "too_long",
        "clipped",
    }
    assert result["total"] == len(candidates)

    reasons = {
        item["voice_id"]: " ".join(item["reject_reasons"])
        for item in result["rejected"]
    }
    assert "语速异常" in reasons["too_fast"]
    assert "语速异常" in reasons["too_slow"]
    assert "静音占比过高" in reasons["too_silent"]
    assert "时长异常" in reasons["too_short"]
    assert "时长异常" in reasons["too_long"]
    assert "削波" in reasons["clipped"]


def test_score_and_filter_sorts_kept_descending() -> None:
    candidates = [
        {
            "voice_id": "lower",
            "metrics": {
                "duration_sec": 6.0,
                "cps": 5.6,
                "silence_ratio": 0.20,
                "peak_clipping": 0.0,
                "rms_db": -24.0,
                "valid": True,
            },
        },
        {
            "voice_id": "higher",
            "metrics": {
                "duration_sec": 6.0,
                "cps": 4.3,
                "silence_ratio": 0.02,
                "peak_clipping": 0.0,
                "rms_db": -18.0,
                "valid": True,
            },
        },
    ]

    result = refine.score_and_filter_candidates(candidates)
    assert [item["voice_id"] for item in result["kept"]] == ["higher", "lower"]
    scores = [item["quality_score"] for item in result["kept"]]
    assert scores == sorted(scores, reverse=True)


# ---------------------------------------------------------------------------
# Blind-review page
# ---------------------------------------------------------------------------
def test_render_review_html_has_persistence_and_shortcuts() -> None:
    groups = [
        {
            "voice_id": "reg_m_test_001",
            "name": "测试人设",
            "description": "测试描述",
            "gender": "M",
            "age": "adult",
            "pack_name": "narrator_core",
            "timbre_tags": ["低沉"],
            "persona_tags": ["克制"],
            "genres": ["悬疑"],
            "sample_text": "清晨的阳光落在安静的街道上。",
            "candidates": [
                {
                    "seed": 101,
                    "audio": "candidates/reg_m_test_001/101.wav",
                    "passed": True,
                    "quality_score": 88.0,
                    "duration_sec": 6.0,
                    "cps": 4.3,
                    "silence_ratio": 0.03,
                }
            ],
        }
    ]

    html = refine.render_review_html(groups)

    assert "localStorage" in html
    assert "localStorage.setItem" in html
    assert "localStorage.getItem" in html
    assert "selected_seeds.json" in html
    assert "download" in html

    # Keyboard shortcuts: Space, 1-6, X, ArrowRight/Enter, ArrowLeft.
    assert 'key === " "' in html or 'key === "Spacebar"' in html
    assert "/^[1-6]$/" in html
    assert 'key === "x"' in html and 'key === "X"' in html
    assert 'key === "ArrowRight"' in html
    assert 'key === "Enter"' in html
    assert 'key === "ArrowLeft"' in html

    assert "__GROUPS_JSON__" not in html
    assert "reg_m_test_001" in html


# ---------------------------------------------------------------------------
# registry.json publishing
# ---------------------------------------------------------------------------
def test_publish_voice_registry_merges_tracks_and_hashes(tmp_path: Path) -> None:
    track_one = tmp_path / "track_one"
    track_two = tmp_path / "track_two"
    output_dir = tmp_path / "publish"

    entries_one = [_voice_entry("neural_yunxi_01", origin_type="neural_seed")]
    entries_two = [_voice_entry("design_sword_01", origin_type="design_curated")]
    artifacts_one = _write_track(track_one, entries_one)
    artifacts_two = _write_track(track_two, entries_two)

    registry = publisher.publish_registry(
        [track_one, track_two],
        output_dir=output_dir,
        base_url="https://cdn.test/voices",
        registry_id="test_registry",
        name="测试音色库",
        version="1.2.3",
        updated_at="2026-12-05T12:00:00Z",
    )

    assert registry["schema_version"] == 1
    assert registry["registry_id"] == "test_registry"
    assert registry["name"] == "测试音色库"
    assert registry["engine_compat"] == "breeze-tts-2"
    assert registry["version"] == "1.2.3"
    assert registry["updated_at"] == "2026-12-05T12:00:00Z"
    assert len(registry["voices"]) == 2

    on_disk = json.loads((output_dir / "registry.json").read_text(encoding="utf-8"))
    assert on_disk == registry

    by_id = {voice["voice_id"]: voice for voice in registry["voices"]}
    for track, artifacts in (
        (entries_one, artifacts_one),
        (entries_two, artifacts_two),
    ):
        voice_id = track[0]["voice_id"]
        breeze, sample = artifacts[voice_id]
        voice = by_id[voice_id]
        assert voice["breeze_sha256"] == hashlib.sha256(breeze).hexdigest()
        assert voice["breeze_size_bytes"] == len(breeze)
        assert voice["sample_sha256"] == hashlib.sha256(sample).hexdigest()
        assert voice["breeze_url"] == (
            f"https://cdn.test/voices/breeze/{voice_id}.breeze"
        )
        assert voice["sample_url"] == (
            f"https://cdn.test/voices/samples/{voice_id}.opus"
        )
        assert (output_dir / "breeze" / f"{voice_id}.breeze").read_bytes() == breeze
        assert (output_dir / "samples" / f"{voice_id}.opus").read_bytes() == sample

    packs = {pack["pack_id"]: pack for pack in registry["packs"]}
    assert registry["packs"][0]["pack_id"] == "core_starter"
    assert packs["core_starter"]["recommended"] is True
    assert packs["core_starter"]["count"] == 2
    assert packs["narrator_core"]["count"] == 2
    assert set(packs["core_starter"]["voice_ids"]) == {
        "neural_yunxi_01",
        "design_sword_01",
    }


def test_publish_rejects_invalid_entries(tmp_path: Path) -> None:
    track = tmp_path / "invalid"
    entry = _voice_entry("bad_voice", origin_type="neural_seed")
    entry["timbre_tags"] = []
    entry["origin_type"] = "not_a_real_origin"
    _write_track(track, [entry])

    with pytest.raises(publisher.PublishError):
        publisher.publish_registry(
            [track], output_dir=tmp_path / "out", base_url="https://cdn.test"
        )


def test_bench_local_voices_cli_generates_breeze_files(tmp_path: Path) -> None:
    bench_dir = tmp_path / "bench_voices"
    exit_code = publisher.main(
        [
            "--bench-local-voices",
            "4",
            "--bench-output-dir",
            str(bench_dir),
        ]
    )
    assert exit_code == 0
    created = sorted(bench_dir.glob("*.breeze"))
    assert len(created) == 4
    assert all(path.stat().st_size > 0 for path in created)

    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = source_dir / "real.breeze"
    source.write_bytes(b"REAL_BREEZE_PAYLOAD")
    copied = publisher.bench_local_voices(bench_dir, 2, source_breeze=source)
    assert len(copied) == 2
    assert all(path.read_bytes() == source.read_bytes() for path in copied)
