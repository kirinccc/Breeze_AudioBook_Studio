"""Batch 2.6 V3 catalog / casting regression tests (T5, T6, T7).

Every LLM and TTS call is mocked; only the real FFmpeg binary is used for the
audio fixtures.  No GPU and no running ``breeze-server`` are required.
"""

from __future__ import annotations

import asyncio
import io
import json
import json as json_module
import math
import os
import re
import subprocess
import sys
import time
import wave
import zipfile
from array import array
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import StudioConfig
from app.main import create_app
from app.pipeline.audio_post import (
    SAMPLE_RATE,
    inspect_reference_audio,
    ogg_opus_duration_ms,
    pcm_to_wav_bytes,
    postprocess_pcm_to_opus,
    resolve_ffmpeg_bin,
)
from app.pipeline.director import ChapterDirector, rank_voices_for_character
from app.pipeline.quality_gate import count_effective_chars
from app.pipeline.voice_pack_importer import import_voice_pack
from app.store.voice_store import VoiceStore

REPO_ROOT = Path(__file__).resolve().parents[1]
AGE_ORDER = ("child", "youth", "adult", "middle", "elder")
AGE_INDEX = {age: index for index, age in enumerate(AGE_ORDER)}
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def _run(coro, timeout: float = 120.0):
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))


def _sine_pcm(
    duration_ms: float, frequency: float = 220.0, amplitude: float = 9000.0
) -> bytes:
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    samples = array("h")
    for index in range(frames):
        value = int(
            round(
                amplitude
                * math.sin(2.0 * math.pi * frequency * index / SAMPLE_RATE)
            )
        )
        samples.append(max(-32768, min(32767, value)))
    return samples.tobytes()


def _real_opus(duration_ms: float, ffmpeg_bin: str) -> bytes:
    return postprocess_pcm_to_opus(
        _sine_pcm(duration_ms), SAMPLE_RATE, ffmpeg_bin=ffmpeg_bin
    )


@pytest.fixture(scope="module")
def ffmpeg_bin() -> str:
    try:
        return resolve_ffmpeg_bin()
    except RuntimeError:  # pragma: no cover - environment without FFmpeg
        pytest.skip("FFmpeg is not available")


class _StubLlmResponse:
    def __init__(self, content: str) -> None:
        self.status_code = 200
        self._content = content

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": {"content": self._content}}]}


def _system_text(payload: dict[str, Any]) -> str:
    messages = payload.get("messages") or []
    if not messages:
        return ""
    return str(messages[0].get("content") or "")


def _user_text(payload: dict[str, Any]) -> str:
    messages = payload.get("messages") or []
    if not messages:
        return ""
    return str(messages[-1].get("content") or "")


# ---------------------------------------------------------------------------
# T5: 120-voice two-layer funnel, five age tiers, zero collision, genre bonus
# ---------------------------------------------------------------------------
# (name, age, persona tag, timbre tag) -- deliberately avoids words that also
# appear in director._PERSONA_TRAITS so the genre bonus is the deciding factor.
T5_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("沈砚", "child", "疏朗", "清越"),
    ("苏晚棠", "child", "娇俏", "清脆"),
    ("顾行舟", "youth", "端方", "醇厚"),
    ("林见月", "youth", "爽利", "磁性"),
    ("谢云归", "adult", "沉敛", "圆润"),
    ("陆听澜", "adult", "谦和", "饱满"),
    ("江映雪", "adult", "清举", "细腻"),
    ("裴远舟", "middle", "朗润", "绵长"),
    ("温岐", "middle", "峭拔", "沉郁"),
    ("秦望岳", "middle", "温吞", "润泽"),
    ("白鹤年", "elder", "清峭", "绵密"),
    ("崔松亭", "elder", "文质", "亮堂"),
)

_T5_GENRES = (["古风"], ["都市"], ["悬疑"], ["轻小说"], ["科幻"], ["历史"], ["通用"])


def _t5_voice(
    voice_id: str,
    name: str,
    gender: str,
    age: str,
    *,
    persona_tags: list[str] | None = None,
    timbre_tags: list[str] | None = None,
    genres: list[str] | None = None,
    description: str = "测试音色",
) -> dict[str, Any]:
    return {
        "voice_id": voice_id,
        "name": name,
        "description": description,
        "voice_type": "personal",
        "gender": gender,
        "ageGroup": age,
        "tags": [],
        "persona_tags": list(persona_tags or []),
        "timbre_tags": list(timbre_tags or []),
        "genres": list(genres or []),
    }


def _build_t5_catalog() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Return ``(121 voices, hero voice lookup)``.

    Twelve male "hero" voices (all carrying ``genres=["古风"]``) each have an
    identical "urban" twin that differs *only* in genre, plus filler voices so
    the catalogue holds 60 male + 60 female voices across all five age tiers.
    """
    narrator = {
        "voice_id": "narr_steady_host",
        "name": "旁白·沉稳男声",
        "description": "沉稳的旁白男声",
        "voice_type": "personal",
        "gender": "M",
        "ageGroup": "adult",
        "tags": [],
        "is_narrator": True,
    }
    voices: list[dict[str, Any]] = []
    heroes: dict[str, dict[str, Any]] = {}
    per_age = {age: 0 for age in AGE_ORDER}
    for index, (name, age, persona, timbre) in enumerate(T5_SPECS):
        per_age[age] += 1
        hero_id = f"char_m_{age}_hero_{index:02d}"
        hero = _t5_voice(
            hero_id,
            f"古风{name}音色",
            "M",
            age,
            persona_tags=[persona],
            timbre_tags=[timbre],
            genres=["古风"],
            description="古风男声",
        )
        twin = _t5_voice(
            f"char_m_{age}_urban_{index:02d}",
            f"都市{name}音色",
            "M",
            age,
            persona_tags=[persona],
            timbre_tags=[timbre],
            genres=["都市"],
            description="都市男声",
        )
        heroes[hero_id] = hero
        voices.extend([hero, twin])

    for gender in ("M", "F"):
        for age in AGE_ORDER:
            needed = 12 - (2 * per_age[age] if gender == "M" else 0)
            for index in range(needed):
                genres = list(_T5_GENRES[index % len(_T5_GENRES)])
                voices.append(
                    _t5_voice(
                        f"char_{gender.lower()}_fill_{age}_{index:03d}",
                        f"{'男' if gender == 'M' else '女'}声填充{age}{index}",
                        gender,
                        age,
                        persona_tags=[f"填充气质{gender}{age}{index}"],
                        timbre_tags=[f"填充质感{gender}{age}{index}"],
                        genres=genres,
                        description="填充音色",
                    )
                )
    return [narrator, *voices], heroes


class _FunnelLlmClient:
    """Stage A returns fixed cards; Stage B attributes every quote."""

    def __init__(self, specs: tuple[tuple[str, str, str, str], ...]) -> None:
        self.specs = specs
        self.stage_a_prompts: list[str] = []
        self.stage_b_prompts: list[str] = []

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx shape
        payload = dict(json or {})
        system = _system_text(payload)
        if '"characters"' in system:
            self.stage_a_prompts.append(system)
            body = {
                "chapter_genre": "古风",
                "characters": [
                    {
                        "name": name,
                        "aliases": [],
                        "gender": "M",
                        "gender_confidence": 0.92,
                        "gender_evidence": "他/少年",
                        "age": age,
                        "persona": f"{name}的本色声线",
                        "persona_tags": [persona],
                        "timbre_tags": [timbre],
                        "role_importance": "lead",
                        "is_minor": False,
                    }
                    for name, age, persona, timbre in self.specs
                ],
            }
            return _StubLlmResponse(json_module.dumps(body, ensure_ascii=False))

        self.stage_b_prompts.append(system)
        items: list[dict[str, Any]] = []
        for line in _user_text(payload).splitlines():
            match = re.match(r"\[Q(\d+)\]\s*(.*)", line)
            if not match:
                continue
            quote = int(match.group(1))
            text = match.group(2)
            spec = next((entry for entry in self.specs if entry[0] in text), None)
            if spec is None:
                continue
            name, age, _persona, _timbre = spec
            items.append(
                {
                    "q": quote,
                    "is_dialogue": True,
                    "speaker": name,
                    "gender": "M",
                    "age": age,
                    "emotion": "",
                    "emotion_level": "none",
                    "vocal": "",
                }
            )
        return _StubLlmResponse(
            json_module.dumps({"items": items}, ensure_ascii=False)
        )


def test_t5_two_layer_funnel_casting_is_unique_and_genre_aware():
    voices, heroes = _build_t5_catalog()
    voice_map = {voice["voice_id"]: voice for voice in voices}
    assert len(voices) == 121
    assert len(heroes) == 12
    assert {voice["ageGroup"] for voice in voices if voice["voice_id"] != "narr_steady_host"} == set(
        AGE_ORDER
    )

    client = _FunnelLlmClient(T5_SPECS)
    config = StudioConfig(
        llm_base_url="http://llm.local/v1",
        llm_api_key="mock-key",
        llm_model="mock-director",
        llm_max_retries=0,
        casting_funnel_threshold=40,
        narration_cfg_gating=True,
        filter_neutral_emotions=True,
        enable_mild_emotions=True,
    )
    director = ChapterDirector(config, http_client=client)
    paragraphs = [
        f"{name}说道：“第{index}句台词由{name}亲口说出。”"
        for index, (name, _age, _persona, _timbre) in enumerate(T5_SPECS)
    ]

    spans, cast = _run(
        director.direct_chapter(
            paragraphs=paragraphs,
            available_voices=[dict(voice) for voice in voices],
            chapter_index=0,
            narrator_voice_id="narr_steady_host",
        )
    )
    assert director.last_director_mode == "llm"

    # -- Layer 1: Stage A never receives the bulk voice roster -------------
    assert len(client.stage_a_prompts) == 1
    stage_a_prompt = client.stage_a_prompts[0]
    assert "候选音色库" not in stage_a_prompt
    assert "完整非旁白列表" not in stage_a_prompt
    assert "char_" not in stage_a_prompt

    # -- Layer 2: Stage B gets the frozen casting table, not the roster ----
    assert client.stage_b_prompts
    chosen_from_spans = {span.voice_id for span in spans if span.is_dialogue}
    assert len(chosen_from_spans) == 12
    for stage_b_prompt in client.stage_b_prompts:
        assert "本章出场角色表" in stage_b_prompt
        assert "候选音色库：\n" not in stage_b_prompt
        assert not re.search(r"^- char_", stage_b_prompt, re.M)
        referenced = set(re.findall(r"char_[A-Za-z0-9_-]+", stage_b_prompt))
        assert referenced == chosen_from_spans

    # -- Casting quality: 12 unique, same-gender, age-accurate voices ------
    dialogue = [span for span in spans if span.is_dialogue]
    assert len(dialogue) == 12
    voice_ids = [span.voice_id for span in dialogue]
    assert len(set(voice_ids)) == 12
    assert all(span.gender == "M" for span in dialogue)
    assert all(span.voice_id in voice_map for span in dialogue)

    by_name = {entry.name: entry for entry in cast}
    assert {name for name, *_rest in T5_SPECS} <= set(by_name)
    chosen_genres = set()
    for index, (name, age, persona, timbre) in enumerate(T5_SPECS):
        entry = by_name[name]
        assert entry.gender == "M"
        assert entry.ageGroup == age
        assert entry.timbreTags == [timbre]
        assert persona in entry.personaTags
        assert entry.voice_id

        chosen_voice = voice_map[entry.voice_id]
        assert chosen_voice["ageGroup"] == age
        assert abs(AGE_INDEX[age] - AGE_INDEX[chosen_voice["ageGroup"]]) < 2
        chosen_genres.add(entry.voice_id)

        # The identical-tag twin only differs in genre; the 古风 bonus wins.
        twin_id = f"char_m_{age}_urban_{index:02d}"
        assert twin_id in voice_map
        assert entry.voice_id != twin_id
        assert voice_map[entry.voice_id]["genres"] == ["古风"]
        assert voice_map[twin_id]["genres"] == ["都市"]

    assert len(chosen_genres & set(heroes)) == 12
    assert len({by_name[name].voice_id for name, *_rest in T5_SPECS}) == 12


# ---------------------------------------------------------------------------
# T6: voice-pack importer core, CLI, Zip Slip guard and desktop API
# ---------------------------------------------------------------------------
PACK_SAMPLE_TEXT = "春风拂过山林，远处传来清脆的鸟鸣声。"


def _write_baked_pack(pack_dir: Path, ffmpeg_bin: str) -> bytes:
    """Create a pre-baked ``.breeze`` + ``sample_file`` pack on disk."""
    pack_dir.mkdir(parents=True, exist_ok=True)
    breeze_bytes = b"BREEZE-PACK\x00" + bytes(range(64))
    (pack_dir / "voice.breeze").write_bytes(breeze_bytes)
    (pack_dir / "sample.opus").write_bytes(_real_opus(3000.0, ffmpeg_bin))
    manifest = {
        "pack_name": "测试古风包",
        "voices": [
            {
                "voice_id": "pack_baked_male",
                "name": "古风·磁性男声",
                "description": "预烘焙的古风男声",
                "gender": "M",
                "age": "adult",
                "timbre_tags": ["磁性"],
                "persona_tags": ["儒雅"],
                "genres": ["古风"],
                "breeze_file": "voice.breeze",
                "sample_file": "sample.opus",
                "sample_text": PACK_SAMPLE_TEXT,
                "language": "zh",
            }
        ],
    }
    (pack_dir / "pack_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return breeze_bytes


def test_t6_prebaked_pack_dry_run_real_import_and_idempotency(
    tmp_path: Path, ffmpeg_bin: str
) -> None:
    pack_dir = tmp_path / "baked_pack"
    breeze_bytes = _write_baked_pack(pack_dir, ffmpeg_bin)
    voices_dir = tmp_path / "baked_voices"
    store = VoiceStore(voices_dir, tmp_path / "baked_seeds")

    dry = _run(
        import_voice_pack(
            pack_dir,
            voice_store=store,
            provider=None,
            dry_run=True,
            ffmpeg_bin=ffmpeg_bin,
        )
    )
    assert dry["imported"] == 1
    assert dry["failed"] == 0
    assert store.load_catalog() == []
    assert not (voices_dir / "pack_baked_male.breeze").exists()
    assert not store.has_sample("pack_baked_male")

    first = _run(
        import_voice_pack(
            pack_dir,
            voice_store=store,
            provider=None,
            dry_run=False,
            ffmpeg_bin=ffmpeg_bin,
        )
    )
    assert first["imported"] == 1, first
    assert first["failed"] == 0, first
    assert first["voice_ids"] == ["pack_baked_male"]

    entry = store.get_voice("pack_baked_male")
    assert entry is not None
    assert entry["gender"] == "M"
    assert entry["age"] == "adult"
    assert entry["timbre_tags"] == ["磁性"]
    assert entry["persona_tags"] == ["儒雅"]
    assert entry["genres"] == ["古风"]
    assert entry["pack_name"] == "测试古风包"
    assert entry["source"] == "pack"
    assert entry["base_cps"] and entry["base_cps"] > 0

    sample_bytes = store.sample_opus_path("pack_baked_male").read_bytes()
    assert sample_bytes[:4] == b"OggS"
    duration_ms = ogg_opus_duration_ms(sample_bytes)
    assert duration_ms is not None and duration_ms > 0
    expected_cps = round(
        count_effective_chars(PACK_SAMPLE_TEXT)[0] / (duration_ms / 1000.0), 2
    )
    assert entry["base_cps"] == expected_cps

    copied = voices_dir / "pack_baked_male.breeze"
    assert copied.is_file()
    assert copied.read_bytes() == breeze_bytes
    assert not list(voices_dir.glob("*.tmp"))

    catalog = json.loads((voices_dir / "catalog_meta.json").read_text("utf-8"))
    assert catalog["voices"][0]["voice_id"] == "pack_baked_male"
    assert catalog["voices"][0]["base_cps"] == expected_cps

    second = _run(
        import_voice_pack(
            pack_dir,
            voice_store=store,
            provider=None,
            dry_run=False,
            ffmpeg_bin=ffmpeg_bin,
        )
    )
    assert second["imported"] == 0
    assert second["skipped"] == 1
    assert second["failed"] == 0


class _MockTtsProvider:
    """Minimal provider recording registration and synthesis calls."""

    provider_name = "fake"

    def __init__(self, synth_ms: float = 2400.0) -> None:
        self.synth_ms = synth_ms
        self.registered: list[dict[str, Any]] = []
        self.synth_calls: list[dict[str, Any]] = []

    async def health(self) -> dict[str, Any]:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict[str, Any]]:
        return []

    async def register_voice(self, **kwargs: Any) -> dict[str, Any]:
        self.registered.append(dict(kwargs))
        metadata = dict(kwargs.get("metadata") or {})
        return {
            "voice_id": metadata.get("voice_id") or f"upstream_{len(self.registered)}",
            "name": kwargs.get("name") or "",
        }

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
        return _sine_pcm(self.synth_ms)


def test_t6_ref_audio_wav_registration_base_cps_and_force(
    tmp_path: Path, ffmpeg_bin: str
) -> None:
    pack_dir = tmp_path / "ref_pack"
    pack_dir.mkdir()
    ref_text = "这是一段用于音色注册的参考音频。"
    sample_text = "音色包样音测算文本。"
    (pack_dir / "ref.wav").write_bytes(
        pcm_to_wav_bytes(_sine_pcm(5000.0), SAMPLE_RATE)
    )
    manifest = {
        "pack_name": "克隆测试包",
        "voices": [
            {
                "voice_id": "pack_ref_female",
                "name": "克隆·清亮女声",
                "description": "参考音频注册的女声",
                "gender": "F",
                "age": "youth",
                "timbre_tags": ["清脆"],
                "persona_tags": ["活泼"],
                "genres": ["都市"],
                "ref_audio": "ref.wav",
                "ref_text": ref_text,
                "sample_text": sample_text,
            }
        ],
    }
    manifest_path = pack_dir / "pack_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    provider = _MockTtsProvider()
    store = VoiceStore(tmp_path / "ref_voices", tmp_path / "ref_seeds")

    result = _run(
        import_voice_pack(
            pack_dir,
            voice_store=store,
            provider=provider,
            ffmpeg_bin=ffmpeg_bin,
        )
    )
    assert result["imported"] == 1, result
    assert result["failed"] == 0, result
    assert len(provider.registered) == 1

    registered = provider.registered[0]
    wav = registered["ref_audio_wav"]
    assert wav[:4] == b"RIFF"
    report = inspect_reference_audio(wav)
    assert report["verdict"] == "good"
    assert report["silenceRatio"] < 0.55
    with wave.open(io.BytesIO(wav), "rb") as reader:
        duration = reader.getnframes() / reader.getframerate()
    assert 4.5 <= duration <= 5.5
    assert registered["metadata"]["voice_id"] == "pack_ref_female"

    assert len(provider.synth_calls) == 1
    expected_cps = round(
        count_effective_chars(sample_text)[0] / (provider.synth_ms / 1000.0), 2
    )
    entry = store.get_voice("pack_ref_female")
    assert entry is not None
    assert entry["gender"] == "F"
    assert entry["age"] == "youth"
    assert entry["timbre_tags"] == ["清脆"]
    assert entry["persona_tags"] == ["活泼"]
    assert entry["genres"] == ["都市"]
    assert entry["base_cps"] == expected_cps
    assert store.has_sample("pack_ref_female")

    # ``force=True`` re-registers and overwrites the catalog metadata.
    manifest["voices"][0]["name"] = "覆盖后的克隆女声"
    manifest["voices"][0]["description"] = "覆盖后的描述"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    forced = _run(
        import_voice_pack(
            pack_dir,
            voice_store=store,
            provider=provider,
            force=True,
            ffmpeg_bin=ffmpeg_bin,
        )
    )
    assert forced["imported"] == 1
    assert forced["skipped"] == 0
    assert len(provider.registered) == 2
    overwritten = store.get_voice("pack_ref_female")
    assert overwritten["name"] == "覆盖后的克隆女声"
    assert overwritten["description"] == "覆盖后的描述"


def test_t6_zip_slip_entry_is_rejected(tmp_path: Path) -> None:
    archive_path = tmp_path / "evil.zip"
    manifest = {
        "pack_name": "恶意包",
        "voices": [
            {
                "voice_id": "evil_voice",
                "gender": "M",
                "age": "adult",
                "breeze_file": "voice.breeze",
            }
        ],
    }
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("pack_manifest.json", json.dumps(manifest, ensure_ascii=False))
        archive.writestr("voice.breeze", b"payload")
        archive.writestr("../../escape.txt", "owned")

    store = VoiceStore(tmp_path / "slip_voices", tmp_path / "slip_seeds")
    with pytest.raises(ValueError, match="traversal"):
        _run(import_voice_pack(archive_path, voice_store=store))
    assert store.load_catalog() == []


def test_t6_cli_dry_run_exits_zero(tmp_path: Path, ffmpeg_bin: str) -> None:
    pack_dir = tmp_path / "cli_pack"
    _write_baked_pack(pack_dir, ffmpeg_bin)
    voices_dir = tmp_path / "cli_voices"
    config_path = tmp_path / "cli_config.json"
    config_path.write_text(
        json.dumps(
            {
                "voices_dir": str(voices_dir),
                "seed_wavs_dir": str(tmp_path / "cli_seeds"),
                "ffmpeg_bin": ffmpeg_bin,
            }
        ),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["BREEZE_STUDIO_CONFIG"] = str(config_path)
    script = REPO_ROOT / "scripts" / "import_voice_pack.py"

    completed = subprocess.run(
        [
            sys.executable,
            str(script),
            str(pack_dir),
            "--dry-run",
            "--voices-dir",
            str(voices_dir),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    assert not (voices_dir / "catalog_meta.json").exists()


class _CountingSupervisor:
    """Records ``mark_voices_changed`` calls for the desktop API import."""

    def __init__(self) -> None:
        self.mark_calls = 0

    def mark_voices_changed(self) -> None:
        self.mark_calls += 1

    def status(self) -> dict[str, Any]:
        return {
            "state": "ready",
            "managed": True,
            "parallel_slots": 1,
            "needs_restart_for_voices": self.mark_calls > 0,
            "pid": 4242,
            "uptime_sec": 1.0,
            "last_error": "",
        }


def _build_zip(pack_dir: Path, archive_path: Path) -> bytes:
    with zipfile.ZipFile(archive_path, "w") as archive:
        for path in sorted(pack_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(pack_dir).as_posix())
    return archive_path.read_bytes()


async def _wait_task(manager, task_id: str, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    record: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        record = manager.get_task(task_id)
        if record is not None and record["status"] in TERMINAL_STATUSES:
            return record
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} did not finish: {record}")


def _facets_map(payload: dict[str, Any], key: str) -> dict[str, int]:
    return {item["value"]: item["count"] for item in payload[key]}


def test_t6_desktop_import_facets_and_patch(tmp_path: Path, ffmpeg_bin: str) -> None:
    pack_dir = tmp_path / "api_pack"
    pack_dir.mkdir()
    sample = _real_opus(2000.0, ffmpeg_bin)
    (pack_dir / "sample.opus").write_bytes(sample)
    (pack_dir / "male.breeze").write_bytes(b"MALE-BREEZE" + bytes(range(32)))
    (pack_dir / "female.breeze").write_bytes(b"FEMALE-BREEZE" + bytes(range(32)))
    manifest = {
        "pack_name": "分面测试包",
        "voices": [
            {
                "voice_id": "facet_male",
                "name": "分面男声",
                "gender": "M",
                "age": "adult",
                "timbre_tags": ["磁性", "低沉"],
                "persona_tags": ["儒雅"],
                "genres": ["古风", "悬疑"],
                "breeze_file": "male.breeze",
                "sample_file": "sample.opus",
                "sample_text": PACK_SAMPLE_TEXT,
            },
            {
                "voice_id": "facet_female",
                "name": "分面女声",
                "gender": "F",
                "age": "youth",
                "timbre_tags": ["清脆", "甜美"],
                "persona_tags": ["俏皮"],
                "genres": ["都市"],
                "breeze_file": "female.breeze",
                "sample_file": "sample.opus",
                "sample_text": PACK_SAMPLE_TEXT,
            },
        ],
    }
    (pack_dir / "pack_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    zip_bytes = _build_zip(pack_dir, tmp_path / "api_pack.zip")

    supervisor = _CountingSupervisor()
    config = StudioConfig(
        data_dir=str(tmp_path / "api_data"),
        voices_dir=str(tmp_path / "api_voices"),
        seed_wavs_dir=str(tmp_path / "api_seeds"),
        ffmpeg_bin=ffmpeg_bin,
        max_quality_retries=0,
        chapter_title_announce=False,
    )
    app = create_app(
        config=config,
        provider=_MockTtsProvider(),
        start_worker=False,
        desktop_secret="desk-secret",
        supervisor=supervisor,
        config_path=tmp_path / "config.yaml",
    )
    headers = {"X-Desktop-Secret": "desk-secret"}
    manager = app.state.task_manager

    expected_entries = manifest["voices"]

    def facet_values(key: str) -> dict[str, int]:
        if key == "pack_name":
            return {manifest["pack_name"]: len(expected_entries)}
        counts: dict[str, int] = {}
        for entry in expected_entries:
            value = entry[key]
            for item in value if isinstance(value, list) else [value]:
                counts[item] = counts.get(item, 0) + 1
        return counts

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://studio.test"
        ) as client:
            response = await client.post(
                "/api/desktop/voices/import-pack",
                headers=headers,
                files={"file": ("pack.zip", zip_bytes, "application/zip")},
            )
            assert response.status_code == 200, response.text
            record = await _wait_task(manager, response.json()["task_id"])
            assert record["status"] == "completed", record
            result = record["result"]
            assert result["imported"] == 2, result
            assert supervisor.mark_calls == 1

            facets = await client.get(
                "/api/desktop/voices/facets", headers=headers
            )
            assert facets.status_code == 200, facets.text
            body = facets.json()
            assert set(body) == {
                "gender",
                "age",
                "genres",
                "timbre_tags",
                "persona_tags",
                "pack_name",
            }
            assert _facets_map(body, "gender") == facet_values("gender")
            assert _facets_map(body, "age") == facet_values("age")
            assert _facets_map(body, "genres") == facet_values("genres")
            assert _facets_map(body, "timbre_tags") == facet_values("timbre_tags")
            assert _facets_map(body, "persona_tags") == facet_values("persona_tags")
            assert _facets_map(body, "pack_name") == facet_values("pack_name")

            patch = await client.patch(
                "/api/desktop/voices/facet_male",
                headers=headers,
                json={
                    "timbre_tags": ["醇厚"],
                    "persona_tags": ["端方"],
                    "genres": ["古风", "历史"],
                    "pack_name": "改名后的包",
                },
            )
            assert patch.status_code == 200, patch.text
            updated = patch.json()["voice"]
            assert updated["timbre_tags"] == ["醇厚"]
            assert updated["persona_tags"] == ["端方"]
            assert updated["genres"] == ["古风", "历史"]
            assert updated["pack_name"] == "改名后的包"

            for bad_cps in (0, -1):
                invalid = await client.patch(
                    "/api/desktop/voices/facet_male",
                    headers=headers,
                    json={"base_cps": bad_cps},
                )
                assert invalid.status_code == 400, invalid.text

    _run(scenario())

    stored = app.state.voice_store.get_voice("facet_male")
    assert stored["pack_name"] == "改名后的包"
    assert stored["genres"] == ["古风", "历史"]


# ---------------------------------------------------------------------------
# T7: rank_voices_for_character top-6 candidates with readable reasons
# ---------------------------------------------------------------------------
def _ranking_voice(
    voice_id: str,
    *,
    gender: str = "M",
    age: str = "adult",
    persona_tags: tuple[str, ...] = ("疏朗",),
    timbre_tags: tuple[str, ...] = ("磁性",),
    genres: tuple[str, ...] = ("古风",),
) -> dict[str, Any]:
    return {
        "voice_id": voice_id,
        "name": f"排序音色{voice_id}",
        "description": "用于排序测试的音色",
        "voice_type": "personal",
        "gender": gender,
        "ageGroup": age,
        "tags": [],
        "persona_tags": list(persona_tags),
        "timbre_tags": list(timbre_tags),
        "genres": list(genres),
    }


def test_t7_rank_voices_top_six_reasons_and_occupancy():
    occupancy = {"vid_used": ["已用角色"]}
    voices = [
        _ranking_voice("vid_used"),
        *[_ranking_voice(f"vid_free_{index}") for index in range(5)],
        _ranking_voice("vid_female", gender="F"),
    ]

    ranked = rank_voices_for_character(
        voices,
        gender="M",
        age_group="adult",
        persona_tags=("疏朗",),
        timbre_tags=("磁性",),
        chapter_genre="古风",
        chapter_used_voices=occupancy,
        limit=6,
    )

    assert len(ranked) == 6
    assert [candidate.score for candidate in ranked] == sorted(
        (candidate.score for candidate in ranked), reverse=True
    )
    assert ranked[-1].voice_id == "vid_used"
    assert ranked[-1].occupied_by == ["已用角色"]
    for candidate in ranked[:-1]:
        assert candidate.occupied_by == []

    # Gender isolation: the female voice never leaks into a male ranking.
    assert all(candidate.gender == "M" for candidate in ranked)
    assert "vid_female" not in {candidate.voice_id for candidate in ranked}

    for candidate in ranked:
        reasons = " ".join(candidate.reasons)
        assert "年龄段精确匹配" in reasons
        assert "命中气质" in reasons
        assert "命中质感" in reasons
        assert "题材匹配" in reasons
    assert "同章音色已被占用" in " ".join(ranked[-1].reasons)
