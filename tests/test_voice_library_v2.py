"""Tests for the extended voice library (WO-1.1): schemas, store, presets, director."""

from __future__ import annotations

import argparse
import asyncio
import base64
import time
from types import SimpleNamespace

import httpx
import pytest

from app import desktop_api
from app.config import StudioConfig
from app.main import create_app
from app.pipeline.audio_post import SAMPLE_RATE, pcm_to_wav_bytes
from app.pipeline.director import (
    ChapterDirector,
    _VoiceInfo,
    _coerce_voice,
    _normalize_age,
)
from app.schemas import VoiceBakeRequest, VoiceProfile
from app.store.voice_store import VoiceStore
from scripts import bake_default_voices as bake_module

# ---------------------------------------------------------------------------
# A. Schemas
# ---------------------------------------------------------------------------


def test_voice_profile_new_field_defaults() -> None:
    profile = VoiceProfile(voice_id="v1", name="测试音色")

    assert profile.language == "zh"
    assert profile.category == "character"
    assert profile.source == "custom"
    assert profile.favorite is False
    assert profile.default_cfg is None
    assert profile.sample_text == ""
    assert profile.has_sample is False


def test_voice_profile_accepts_legacy_payload() -> None:
    legacy = {
        "voice_id": "legacy_voice",
        "name": "旧音色",
        "description": "旧版本写下的目录条目",
        "voice_type": "personal",
        "gender": "F",
        "age": "adult",
        "tags": ["温柔"],
        "is_narrator": False,
    }

    profile = VoiceProfile.model_validate(legacy)

    assert profile.voice_id == "legacy_voice"
    assert profile.tags == ["温柔"]
    assert profile.language == "zh"
    assert profile.category == "character"
    assert profile.source == "custom"
    assert profile.default_cfg is None


def test_voice_bake_request_extended_defaults() -> None:
    request = VoiceBakeRequest(name="烘焙", description="描述", sample_text="样音")

    assert request.language == "zh"
    assert request.category == "character"
    assert request.source == "preset"

    custom = VoiceBakeRequest(
        name="烘焙",
        description="描述",
        sample_text="样音",
        language="en",
        category="narrator",
        source="designed",
    )
    assert (custom.language, custom.category, custom.source) == (
        "en",
        "narrator",
        "designed",
    )


# ---------------------------------------------------------------------------
# B. VoiceStore
# ---------------------------------------------------------------------------


def _store(tmp_path) -> VoiceStore:
    return VoiceStore(tmp_path / "voices", tmp_path / "seeds")


def test_samples_dir_and_sample_opus_lifecycle(tmp_path) -> None:
    store = _store(tmp_path)
    voice_id = "char_sample"

    assert store.samples_dir == tmp_path / "voices" / "samples"
    assert store.has_sample(voice_id) is False
    assert store.delete_sample_opus(voice_id) is False

    path = store.write_sample_opus(voice_id, b"opus-bytes")

    assert path == store.samples_dir / f"{voice_id}.opus"
    assert path.is_file()
    assert path.read_bytes() == b"opus-bytes"
    assert store.has_sample(voice_id) is True
    assert store.delete_sample_opus(voice_id) is True
    assert store.has_sample(voice_id) is False

    assert store.has_sample("../escape") is False
    with pytest.raises(ValueError):
        store.sample_opus_path("../escape")


def test_delete_voice_removes_sample_opus(tmp_path) -> None:
    store = _store(tmp_path)
    voice_id = "char_delete"
    store.save_voice_metadata(voice_id, "待删除音色")
    sample_path = store.write_sample_opus(voice_id, b"opus")

    assert store.delete_voice(voice_id) is True
    assert not sample_path.exists()
    assert store.has_sample(voice_id) is False
    assert store.get_voice(voice_id) is None


def test_update_voice_metadata_updates_and_validates(tmp_path) -> None:
    store = _store(tmp_path)
    store.save_voice_metadata("char_update", "旧名字", description="旧描述")

    updated = store.update_voice_metadata(
        "char_update",
        {
            "name": "新名字",
            "description": "新描述",
            "gender": "f",
            "age": "middle",
            "language": "en",
            "category": "podcast",
            "source": "cloned",
            "tags": [" 温柔 ", "温柔", "知性"],
            "is_narrator": "是",
            "favorite": 1,
            "default_cfg": 3.2,
            "sample_text": "这是样音文本。",
        },
    )

    assert updated is not None
    assert updated["name"] == "新名字"
    assert updated["description"] == "新描述"
    assert updated["gender"] == "F"
    assert updated["age"] == "middle"
    assert updated["language"] == "en"
    assert updated["category"] == "podcast"
    assert updated["source"] == "cloned"
    assert updated["tags"] == ["温柔", "知性"]
    assert updated["is_narrator"] is True
    assert updated["favorite"] is True
    assert updated["default_cfg"] == 3.2
    assert updated["sample_text"] == "这是样音文本。"
    assert store.get_voice("char_update")["name"] == "新名字"

    assert store.update_voice_metadata("missing_voice", {"name": "x"}) is None

    with pytest.raises(ValueError):
        store.update_voice_metadata("char_update", {"default_cfg": 9.0})
    with pytest.raises(ValueError):
        store.update_voice_metadata("char_update", {"gender": "X"})

    cleared = store.update_voice_metadata("char_update", {"default_cfg": None})
    assert cleared is not None
    assert cleared["default_cfg"] is None
    assert store.get_voice("char_update")["default_cfg"] is None


def test_merge_with_server_voices_extended_fields(tmp_path) -> None:
    store = _store(tmp_path)
    store.save_voice_metadata(
        "char_local",
        "本地音色",
        language="en",
        category="podcast",
        source="cloned",
        favorite=True,
        default_cfg=2.5,
        sample_text="本地样音",
    )
    store.write_sample_opus("char_local", b"opus")
    store.save_voice_metadata("char_plain", "普通音色")
    store.save_voice_metadata("narr_plain", "旁白音色", is_narrator=True)
    store.save_voice_metadata("char_bad_cfg", "越界音色", default_cfg=9.0)

    profiles = {
        profile.voice_id: profile
        for profile in store.merge_with_server_voices(
            [{"voice_id": "upstream_one", "name": "上游音色"}]
        )
    }

    local = profiles["char_local"]
    assert local.language == "en"
    assert local.category == "podcast"
    assert local.source == "cloned"
    assert local.favorite is True
    assert local.default_cfg == 2.5
    assert local.sample_text == "本地样音"
    assert local.has_sample is True

    plain = profiles["char_plain"]
    assert plain.language == "zh"
    assert plain.category == "character"
    assert plain.source == "custom"
    assert plain.favorite is False
    assert plain.default_cfg is None
    assert plain.has_sample is False

    narrator = profiles["narr_plain"]
    assert narrator.is_narrator is True
    assert narrator.category == "narrator"

    assert profiles["char_bad_cfg"].default_cfg is None
    assert "upstream_one" in profiles


# ---------------------------------------------------------------------------
# C. Bake presets
# ---------------------------------------------------------------------------

NEW_PRESETS = {
    "narr_male_suspense": (
        "旁白·悬疑低沉",
        "M",
        "adult",
        "narrator",
        "zh",
        103,
        True,
        ("旁白", "悬疑", "低沉", "克制", "磁感"),
    ),
    "narr_male_doc": (
        "旁白·纪实播讲",
        "M",
        "middle",
        "narrator",
        "zh",
        104,
        True,
        ("旁白", "纪实", "厚重", "大气", "纪录片"),
    ),
    "char_m_child_bright": (
        "男童·清脆灵动",
        "M",
        "child",
        "character",
        "zh",
        501,
        False,
        ("童声", "男童", "清脆", "天真", "活泼"),
    ),
    "char_f_child_sweet": (
        "女童·软萌可爱",
        "F",
        "child",
        "character",
        "zh",
        502,
        False,
        ("童声", "女童", "软萌", "奶音", "可爱"),
    ),
    "char_m_urban_lead": (
        "都市·清朗男主",
        "M",
        "youth",
        "character",
        "zh",
        601,
        False,
        ("都市", "现代", "男主", "清朗", "自然"),
    ),
    "char_f_urban_lead": (
        "都市·明快女主",
        "F",
        "youth",
        "character",
        "zh",
        602,
        False,
        ("都市", "现代", "女主", "明快", "自然"),
    ),
    "char_m_urban_exec": (
        "职场·沉稳精英",
        "M",
        "middle",
        "character",
        "zh",
        603,
        False,
        ("职场", "精英", "沉稳", "理性", "商务"),
    ),
    "char_f_urban_warm": (
        "职场·知性前辈",
        "F",
        "middle",
        "character",
        "zh",
        604,
        False,
        ("职场", "知性", "从容", "温和", "成熟"),
    ),
    "pod_male_chat": (
        "播客·轻松对谈男",
        "M",
        "youth",
        "podcast",
        "zh",
        701,
        False,
        ("播客", "聊天", "轻松", "口语", "松弛"),
    ),
    "pod_female_chat": (
        "播客·暖心对谈女",
        "F",
        "youth",
        "podcast",
        "zh",
        702,
        False,
        ("播客", "聊天", "暖心", "亲切", "自然"),
    ),
    "char_f_bilingual": (
        "双语·清澈知性女",
        "F",
        "adult",
        "narrator",
        "zh-en",
        703,
        True,
        ("双语", "英文", "知性", "清晰", "现代"),
    ),
    "char_m_humor_pal": (
        "配角·风趣市井男",
        "M",
        "adult",
        "character",
        "zh",
        605,
        False,
        ("风趣", "搞笑", "接地气", "爽朗", "配角"),
    ),
}

OLD_VOICE_IDS = (
    "narr_male_steady",
    "narr_female_warm",
    "char_m_youth_bright",
    "char_m_youth_steady",
    "char_m_adult_gentle",
    "char_m_adult_cold",
    "char_m_adult_uncle",
    "char_m_adult_rough",
    "char_m_adult_sly",
    "char_m_elder_sage",
    "char_f_youth_lively",
    "char_f_youth_sweet",
    "char_f_adult_cold",
    "char_f_adult_gentle",
    "char_f_adult_capable",
    "char_f_adult_charm",
    "char_f_elder_kind",
    "char_m_elder_stern",
    "char_m_elder_sly",
    "char_m_youth_arrogant",
    "char_f_youth_cold",
    "char_f_adult_warm_sister",
    "char_f_elder_stern",
    "char_u_system_ai",
)

OLD_SEEDS = {
    "narr_male_steady": 101,
    "narr_female_warm": 102,
    "char_m_youth_bright": 201,
    "char_m_youth_steady": 202,
    "char_m_adult_gentle": 203,
    "char_m_adult_cold": 204,
    "char_m_adult_uncle": 205,
    "char_m_adult_rough": 206,
    "char_m_adult_sly": 207,
    "char_m_elder_sage": 208,
    "char_f_youth_lively": 301,
    "char_f_youth_sweet": 302,
    "char_f_adult_cold": 303,
    "char_f_adult_gentle": 304,
    "char_f_adult_capable": 305,
    "char_f_adult_charm": 306,
    "char_f_elder_kind": 307,
    "char_m_elder_stern": 209,
    "char_m_elder_sly": 210,
    "char_m_youth_arrogant": 211,
    "char_f_youth_cold": 308,
    "char_f_adult_warm_sister": 309,
    "char_f_elder_stern": 310,
    "char_u_system_ai": 401,
}


def test_default_voices_have_36_unique_presets() -> None:
    presets = bake_module.DEFAULT_VOICES

    assert len(presets) == 36
    assert len({preset.voice_id for preset in presets}) == 36
    assert len({preset.name for preset in presets}) == 36
    assert len({preset.seed for preset in presets}) == 36
    assert tuple(preset.voice_id for preset in presets[:24]) == OLD_VOICE_IDS
    assert {preset.voice_id: preset.seed for preset in presets[:24]} == OLD_SEEDS

    assert presets[0].category == "narrator"
    assert presets[1].category == "narrator"
    assert presets[23].category == "system"
    for preset in presets[2:23]:
        assert preset.category == "character"
        assert preset.language == "zh"


def test_new_presets_match_specification() -> None:
    presets = {preset.voice_id: preset for preset in bake_module.DEFAULT_VOICES}

    assert set(NEW_PRESETS) == {
        preset.voice_id for preset in bake_module.DEFAULT_VOICES[24:]
    }
    for voice_id, expected in NEW_PRESETS.items():
        (
            name,
            gender,
            age,
            category,
            language,
            seed,
            is_narrator,
            tags,
        ) = expected
        preset = presets[voice_id]
        assert preset.name == name
        assert preset.gender == gender
        assert preset.age == age
        assert preset.category == category
        assert preset.language == language
        assert preset.seed == seed
        assert preset.is_narrator is is_narrator
        assert preset.tags == tags
        assert preset.description
        assert 28 <= len(preset.sample_text) <= 42
        assert "，" in preset.sample_text
        assert preset.sample_text.endswith(("。", "！", "？"))


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self) -> None:
        self.voices: list[dict] = []
        self.posts: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, _path: str) -> _FakeResponse:
        return _FakeResponse({"voices": self.voices})

    def post(self, _path: str, json=None) -> _FakeResponse:  # noqa: A002
        payload = dict(json or {})
        self.posts.append(payload)
        self.voices.append(
            {
                "voice_id": payload.get("voice_id", ""),
                "name": payload.get("name", ""),
                "gender": payload.get("gender", ""),
                "age": payload.get("age", ""),
            }
        )
        return _FakeResponse({"voice_id": payload.get("voice_id", "")})


def test_run_bake_payload_carries_language_and_category(monkeypatch) -> None:
    client = _FakeClient()
    monkeypatch.setattr(bake_module, "_new_client", lambda _args, _timeout: client)
    preset = next(
        item for item in bake_module.DEFAULT_VOICES if item.voice_id == "char_f_bilingual"
    )
    args = argparse.Namespace(
        studio_url=bake_module.DEFAULT_STUDIO_URL,
        token="",
        cfg_scale=bake_module.DEFAULT_CFG_SCALE,
        only=preset.voice_id,
        force=True,
        dry_run=False,
    )

    assert bake_module.run_bake(args, [preset]) == 0
    assert client.posts[0]["language"] == "zh-en"
    assert client.posts[0]["category"] == "narrator"


# ---------------------------------------------------------------------------
# D. Director age handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("child", "child"),
        ("kid", "child"),
        ("童声", "child"),
        ("儿童", "child"),
        ("孩童", "child"),
        ("幼童", "child"),
        ("middle", "middle"),
        ("中年", "middle"),
        ("大叔", "middle"),
        ("adult", "adult"),
        ("mature", "adult"),
        ("elder", "elder"),
        ("youth", "youth"),
        ("未知", ""),
    ],
)
def test_normalize_age_extended_values(value: str, expected: str) -> None:
    assert _normalize_age(value) == expected


def _voice(
    voice_id: str,
    *,
    gender: str = "M",
    age_group: str = "adult",
    name: str = "",
) -> _VoiceInfo:
    return _VoiceInfo(
        voice_id=voice_id,
        name=name or voice_id,
        gender=gender,
        age_group=age_group,
        description="普通角色声线",
        voice_type="personal",
    )


def test_pick_voice_prefers_child_when_available() -> None:
    director = ChapterDirector()
    child = _voice("char_m_child", age_group="child", name="男童·清脆")
    youth = _voice("char_m_youth", age_group="youth", name="少年·清朗")

    picked = director._pick_voice(
        [youth, child],
        gender="M",
        age_group="child",
        persona="",
        used_counts={},
        narrator_id="",
    )

    assert picked.voice_id == "char_m_child"


def test_pick_voice_falls_back_to_youth_without_child() -> None:
    director = ChapterDirector()
    youth = _voice("char_m_youth", age_group="youth", name="少年·清朗")
    adult = _voice("char_m_adult", age_group="adult", name="成年·沉稳")

    picked = director._pick_voice(
        [adult, youth],
        gender="M",
        age_group="child",
        persona="",
        used_counts={},
        narrator_id="",
    )

    assert picked.voice_id == "char_m_youth"


def test_middle_age_voice_is_preserved_as_middle() -> None:
    assert _normalize_age("middle") == "middle"

    voice = _coerce_voice(
        {
            "voice_id": "char_m_middle",
            "name": "中年·沉稳男声",
            "description": "普通成年男性声线",
            "gender": "M",
            "age": "middle",
        }
    )

    assert voice is not None
    assert voice.age_group == "middle"

# ---------------------------------------------------------------------------
# E. Desktop HTTP API -- voice editing, samples, bake, preview, clone, audition
# ---------------------------------------------------------------------------

_API_SECRET = "voice-lib-secret"


def _api_pcm(duration_ms: float, value: int = 1200) -> bytes:
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    return value.to_bytes(2, "little", signed=True) * frames


def _fake_postprocess(
    pcm,
    sample_rate=SAMPLE_RATE,
    bitrate="40k",
    ffmpeg_bin="",
    compression_level=5,
    **_kwargs,
):
    return b"OggS" + b"opus" + bytes(pcm[:8])


class _ApiProvider:
    provider_name = "fake"

    def __init__(self) -> None:
        self.server_voices: list[dict] = []
        self.synth_calls: list[dict] = []
        self.design_calls: list[dict] = []
        self.registered: list[dict] = []
        self.synth_error: Exception | None = None
        self.register_error: Exception | None = None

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
                "cfg_scale": cfg_scale,
                "seed": seed,
            }
        )
        if self.synth_error is not None:
            raise self.synth_error
        return _api_pcm(180, len(self.synth_calls))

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
        return _api_pcm(150, len(self.design_calls))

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
        if self.register_error is not None:
            raise self.register_error
        return {
            "voice_id": str((metadata or {}).get("voice_id") or f"upstream_{len(self.registered)}"),
            "name": name,
        }


class _ApiSupervisor:
    def __init__(self) -> None:
        self.needs_restart_for_voices = False

    def mark_voices_changed(self) -> None:
        self.needs_restart_for_voices = True


@pytest.fixture()
def api_env(tmp_path, monkeypatch) -> SimpleNamespace:
    monkeypatch.setattr(desktop_api, "postprocess_pcm_to_opus", _fake_postprocess)
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        studio_token="lan-token",
        port=8099,
    )
    provider = _ApiProvider()
    supervisor = _ApiSupervisor()
    app = create_app(
        config=config,
        provider=provider,
        start_worker=False,
        desktop_secret=_API_SECRET,
        supervisor=supervisor,
        config_path=tmp_path / "config.yaml",
    )
    return SimpleNamespace(
        tmp_path=tmp_path,
        config=config,
        app=app,
        provider=provider,
        supervisor=supervisor,
        headers={"X-Desktop-Secret": _API_SECRET},
        voice_store=app.state.voice_store,
        manager=app.state.task_manager,
    )


def _api_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://studio.test",
    )


async def _wait_api_task(env: SimpleNamespace, task_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    record: dict | None = None
    while time.monotonic() < deadline:
        record = env.manager.get_task(task_id)
        if record is not None and record["status"] in {"completed", "failed", "cancelled"}:
            return record
        await asyncio.sleep(0.01)
    raise AssertionError(f"task {task_id} did not finish: {record}")


def test_patch_voice_updates_metadata_and_has_sample(api_env: SimpleNamespace) -> None:
    api_env.voice_store.save_voice_metadata("char_patch", "旧名字")

    async def scenario() -> None:
        async with _api_client(api_env.app) as client:
            response = await client.patch(
                "/api/desktop/voices/char_patch",
                headers=api_env.headers,
                json={
                    "name": "新名字",
                    "description": "新描述",
                    "gender": "f",
                    "age": "youth",
                    "language": "en",
                    "category": "podcast",
                    "tags": ["温柔", "知性"],
                    "isNarrator": True,
                    "favorite": True,
                    "defaultCfg": 3.2,
                    "sampleText": "这是新的样音文本。",
                },
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["updated"] is True
            voice = body["voice"]
            assert voice["voice_id"] == "char_patch"
            assert voice["name"] == "新名字"
            assert voice["gender"] == "F"
            assert voice["language"] == "en"
            assert voice["category"] == "podcast"
            assert voice["tags"] == ["温柔", "知性"]
            assert voice["is_narrator"] is True
            assert voice["favorite"] is True
            assert voice["default_cfg"] == 3.2
            assert voice["sample_text"] == "这是新的样音文本。"
            assert voice["has_sample"] is False

            api_env.voice_store.write_sample_opus("char_patch", b"opus")
            second = await client.patch(
                "/api/desktop/voices/char_patch",
                headers=api_env.headers,
                json={"favorite": False, "default_cfg": None},
            )
            assert second.status_code == 200
            second_voice = second.json()["voice"]
            assert second_voice["has_sample"] is True
            assert second_voice["favorite"] is False
            assert second_voice["default_cfg"] is None
            assert second_voice["name"] == "新名字"

    asyncio.run(scenario())
    entry = api_env.voice_store.get_voice("char_patch")
    assert entry is not None
    assert entry["language"] == "en"
    assert entry["default_cfg"] is None


def test_patch_voice_validation_and_upstream_lookup(api_env: SimpleNamespace) -> None:
    api_env.voice_store.save_voice_metadata("char_val", "校验音色")

    async def scenario() -> None:
        async with _api_client(api_env.app) as client:
            invalid_id = await client.patch(
                "/api/desktop/voices/bad id",
                headers=api_env.headers,
                json={"name": "x"},
            )
            assert invalid_id.status_code == 400

            for payload in (
                {"gender": "X"},
                {"defaultCfg": 9.0},
                {"defaultCfg": "3.0"},
                {"tags": "not-a-list"},
                {"isNarrator": "yes"},
                {"name": 7},
                {"sampleText": 1},
            ):
                response = await client.patch(
                    "/api/desktop/voices/char_val",
                    headers=api_env.headers,
                    json=payload,
                )
                assert response.status_code == 400, (payload, response.text)

            missing = await client.patch(
                "/api/desktop/voices/missing_voice",
                headers=api_env.headers,
                json={"name": "x"},
            )
            assert missing.status_code == 404

            api_env.provider.server_voices = [
                {
                    "voice_id": "up_patch",
                    "name": "上游音色",
                    "description": "上游描述",
                    "gender": "F",
                    "age": "adult",
                    "tags": ["上游"],
                }
            ]
            upstream = await client.patch(
                "/api/desktop/voices/up_patch",
                headers=api_env.headers,
                json={"name": "上游改名", "defaultCfg": 2.0},
            )
            assert upstream.status_code == 200, upstream.text
            voice = upstream.json()["voice"]
            assert voice["name"] == "上游改名"
            assert voice["description"] == "上游描述"
            assert voice["default_cfg"] == 2.0

    asyncio.run(scenario())
    entry = api_env.voice_store.get_voice("up_patch")
    assert entry is not None
    assert entry["description"] == "上游描述"


def test_voice_sample_cache_hit_refresh_and_errors(api_env: SimpleNamespace) -> None:
    api_env.voice_store.save_voice_metadata(
        "char_sample_voice",
        "样音音色",
        sample_text="自定义样音文本。",
        default_cfg=2.0,
    )
    api_env.voice_store.write_sample_opus("char_sample_voice", b"cached-sample")

    async def scenario() -> None:
        async with _api_client(api_env.app) as client:
            cached = await client.get(
                "/api/desktop/voices/char_sample_voice/sample",
                headers=api_env.headers,
            )
            assert cached.status_code == 200
            assert cached.content == b"cached-sample"
            assert cached.headers["content-type"].startswith("audio/ogg")
            assert cached.headers["cache-control"] == "no-cache"
            assert api_env.provider.synth_calls == []

            refreshed = await client.get(
                "/api/desktop/voices/char_sample_voice/sample?refresh=true",
                headers=api_env.headers,
            )
            assert refreshed.status_code == 200, refreshed.text
            assert refreshed.content.startswith(b"OggS")
            call = api_env.provider.synth_calls[-1]
            assert call["text"] == "自定义样音文本。"
            assert call["cfg_scale"] == 2.0
            assert (
                api_env.voice_store.sample_opus_path("char_sample_voice")
                .read_bytes()
                .startswith(b"OggS")
            )

            preset = await client.get(
                "/api/desktop/voices/narr_male_steady/sample",
                headers=api_env.headers,
            )
            assert preset.status_code == 200, preset.text
            expected = next(
                item for item in bake_module.DEFAULT_VOICES if item.voice_id == "narr_male_steady"
            )
            assert api_env.provider.synth_calls[-1]["text"] == expected.sample_text
            assert api_env.provider.synth_calls[-1]["cfg_scale"] is None
            assert api_env.voice_store.has_sample("narr_male_steady") is True
            assert api_env.voice_store.has_sample("narr_female_warm") is False

            missing = await client.get(
                "/api/desktop/voices/missing_voice/sample",
                headers=api_env.headers,
            )
            assert missing.status_code == 404

            invalid_id = await client.get(
                "/api/desktop/voices/bad id/sample",
                headers=api_env.headers,
            )
            assert invalid_id.status_code == 400

            api_env.provider.synth_error = RuntimeError("engine offline")
            unavailable = await client.get(
                "/api/desktop/voices/char_sample_voice/sample?refresh=true",
                headers=api_env.headers,
            )
            assert unavailable.status_code == 503

    asyncio.run(scenario())


def test_bake_overrides_and_generated_sample(api_env: SimpleNamespace) -> None:
    async def scenario() -> None:
        async with _api_client(api_env.app) as client:
            response = await client.post(
                "/api/desktop/voices/defaults/bake",
                headers=api_env.headers,
                json={
                    "voiceIds": ["narr_male_steady"],
                    "overrides": {
                        "narr_male_steady": {
                            "seed": 909,
                            "description": "重烘描述",
                            "sampleText": "重烘样音文本。",
                            "cfgScale": 4.1,
                        }
                    },
                },
            )
            assert response.status_code == 200, response.text
            record = await _wait_api_task(api_env, response.json()["task_id"])
            assert record["status"] == "completed", record
            assert record["result"]["baked"] == 1

            for payload in (
                {"voiceIds": ["narr_male_steady"], "overrides": []},
                {
                    "voiceIds": ["narr_male_steady"],
                    "overrides": {"narr_male_steady": {"cfgScale": 9.0}},
                },
                {
                    "voiceIds": ["narr_male_steady"],
                    "overrides": {"narr_male_steady": {"seed": 1.5}},
                },
                {
                    "voiceIds": ["narr_male_steady"],
                    "overrides": {"narr_male_steady": "bad"},
                },
            ):
                invalid = await client.post(
                    "/api/desktop/voices/defaults/bake",
                    headers=api_env.headers,
                    json=payload,
                )
                assert invalid.status_code == 400, (payload, invalid.text)

    asyncio.run(scenario())
    assert api_env.provider.design_calls == [
        {
            "text": "重烘样音文本。",
            "voice_description": "重烘描述",
            "cfg_scale": 4.1,
            "seed": 909,
        }
    ]
    entry = api_env.voice_store.get_voice("narr_male_steady")
    assert entry is not None
    assert entry["language"] == "zh"
    assert entry["category"] == "narrator"
    assert entry["source"] == "preset"
    assert entry["default_cfg"] == 4.1
    assert entry["description"] == "重烘描述"
    assert entry["sample_text"] == "重烘样音文本。"
    sample_path = api_env.voice_store.sample_opus_path("narr_male_steady")
    assert sample_path.is_file()
    assert sample_path.read_bytes().startswith(b"OggS")


def test_save_preview_uses_cached_audio_without_reinference(api_env: SimpleNamespace) -> None:
    preview_id = api_env.voice_store.create_preview(
        pcm_to_wav_bytes(_api_pcm(200), SAMPLE_RATE),
        transcript="预览参考文本",
        metadata={
            "voice_description": "预览音色描述",
            "gender": "F",
            "age": "adult",
            "guidance_scale": 3.0,
            "seed": 5,
        },
    )
    missing_id = "preview_aaaaaaaaaaaa"

    async def scenario() -> None:
        async with _api_client(api_env.app) as client:
            response = await client.post(
                "/api/desktop/voices/save-preview",
                headers=api_env.headers,
                json={
                    "previewId": preview_id,
                    "name": "预览保存音色",
                    "language": "en",
                    "category": "podcast",
                    "tags": ["预览"],
                    "isNarrator": False,
                    "defaultCfg": 2.8,
                },
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["saved"] is True
            assert body["needs_engine_restart"] is True
            assert body["voice_id"].startswith("char_")
            voice = body["voice"]
            assert voice["name"] == "预览保存音色"
            assert voice["description"] == "预览音色描述"
            assert voice["source"] == "designed"
            assert voice["language"] == "en"
            assert voice["category"] == "podcast"
            assert voice["default_cfg"] == 2.8
            assert voice["has_sample"] is True
            assert api_env.provider.design_calls == []
            assert api_env.provider.synth_calls == []
            assert api_env.provider.registered[0]["ref_text"] == "预览参考文本"
            assert api_env.voice_store.has_sample(body["voice_id"]) is True

            for payload in (
                {"previewId": preview_id, "name": ""},
                {"previewId": "", "name": "x"},
                {"previewId": preview_id, "name": "x", "defaultCfg": 9.0},
                {"previewId": "bad-id", "name": "x"},
            ):
                invalid = await client.post(
                    "/api/desktop/voices/save-preview",
                    headers=api_env.headers,
                    json=payload,
                )
                assert invalid.status_code == 400, (payload, invalid.text)

            missing = await client.post(
                "/api/desktop/voices/save-preview",
                headers=api_env.headers,
                json={"previewId": missing_id, "name": "x"},
            )
            assert missing.status_code == 404

            second_preview = api_env.voice_store.create_preview(
                pcm_to_wav_bytes(_api_pcm(100), SAMPLE_RATE), transcript="第二次"
            )
            api_env.provider.register_error = NotImplementedError("unsupported")
            not_implemented = await client.post(
                "/api/desktop/voices/save-preview",
                headers=api_env.headers,
                json={"previewId": second_preview, "name": "x"},
            )
            assert not_implemented.status_code == 501

            api_env.provider.register_error = RuntimeError("upstream down")
            bad_gateway = await client.post(
                "/api/desktop/voices/save-preview",
                headers=api_env.headers,
                json={"previewId": second_preview, "name": "x"},
            )
            assert bad_gateway.status_code == 502

    asyncio.run(scenario())


def test_clone_extended_metadata_and_sample(api_env: SimpleNamespace) -> None:
    wav_path = api_env.tmp_path / "clone_ref.wav"
    wav_path.write_bytes(pcm_to_wav_bytes(_api_pcm(120), SAMPLE_RATE))

    async def scenario() -> None:
        async with _api_client(api_env.app) as client:
            response = await client.post(
                "/api/desktop/voices/clone",
                headers=api_env.headers,
                json={
                    "name": "克隆音色",
                    "refText": "克隆参考文本",
                    "wavPath": str(wav_path),
                    "voiceId": "clone_ext",
                    "language": "en",
                    "category": "podcast",
                    "defaultCfg": 2.5,
                },
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["voice_id"] == "clone_ext"
            voice = body["voice"]
            assert voice["source"] == "cloned"
            assert voice["language"] == "en"
            assert voice["category"] == "podcast"
            assert voice["default_cfg"] == 2.5
            assert voice["has_sample"] is True

            invalid = await client.post(
                "/api/desktop/voices/clone",
                headers=api_env.headers,
                json={
                    "name": "非法音色",
                    "refText": "参考",
                    "wavPath": str(wav_path),
                    "voiceId": "clone_bad",
                    "defaultCfg": 9.0,
                },
            )
            assert invalid.status_code == 400

    asyncio.run(scenario())
    entry = api_env.voice_store.get_voice("clone_ext")
    assert entry is not None
    assert entry["source"] == "cloned"
    assert entry["language"] == "en"
    assert entry["category"] == "podcast"
    assert entry["default_cfg"] == 2.5
    assert api_env.voice_store.has_sample("clone_ext") is True


def test_audition_batch_serial_output_and_limits(api_env: SimpleNamespace) -> None:
    async def scenario() -> None:
        async with _api_client(api_env.app) as client:
            response = await client.post(
                "/api/desktop/voices/audition-batch",
                headers=api_env.headers,
                json={
                    "voiceIds": ["aud_one", "aud_two"],
                    "text": "批量试听文本。",
                    "instruction": "温柔一些",
                    "cfgScale": 3.0,
                    "seed": 7,
                },
            )
            assert response.status_code == 200, response.text
            items = response.json()["items"]
            assert len(items) == 2
            assert [item["voiceId"] for item in items] == ["aud_one", "aud_two"]
            for item in items:
                assert item["mimeType"] == "audio/ogg"
                assert item["durationMs"] > 0
                assert base64.b64decode(item["audioBase64"]).startswith(b"OggS")

            assert [call["voice_id"] for call in api_env.provider.synth_calls] == [
                "aud_one",
                "aud_two",
            ]
            assert api_env.provider.synth_calls[0]["text"] == "批量试听文本。"
            assert api_env.provider.synth_calls[0]["instruction"] == "温柔一些"
            assert api_env.provider.synth_calls[0]["cfg_scale"] == 3.0
            assert api_env.provider.synth_calls[0]["seed"] == 7

            for payload in (
                {"voiceIds": [], "text": "x"},
                {
                    "voiceIds": ["v1", "v2", "v3", "v4", "v5"],
                    "text": "x",
                },
                {"voiceIds": ["bad id"], "text": "x"},
                {"voiceIds": ["aud_one"], "text": "   "},
                {"voiceIds": ["aud_one"], "text": "x", "cfgScale": 9.0},
                {"voiceIds": ["aud_one"], "text": "x", "seed": 1.5},
            ):
                invalid = await client.post(
                    "/api/desktop/voices/audition-batch",
                    headers=api_env.headers,
                    json=payload,
                )
                assert invalid.status_code == 400, (payload, invalid.text)

            api_env.provider.synth_error = RuntimeError("engine offline")
            unavailable = await client.post(
                "/api/desktop/voices/audition-batch",
                headers=api_env.headers,
                json={"voiceIds": ["aud_one"], "text": "x"},
            )
            assert unavailable.status_code == 502

    asyncio.run(scenario())
