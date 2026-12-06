"""Offline tests for persona-driven voice design (Slice 3A)."""
from __future__ import annotations
import asyncio
import json
from types import SimpleNamespace
import httpx
import pytest
from app import desktop_api
from app.config import StudioConfig
from app.main import create_app
from app.pipeline.audio_post import SAMPLE_RATE
from app.pipeline.persona_designer import analyze_character_for_voice_design
from app.schemas import CastEntry
BOOK = "a" * 64
SECRET = "desk-secret"
CHARACTER = "沈砚"
NEUTRAL = "他坐在窗边，安静地看着院子里的树叶缓缓落下，语气平和而自然。"
class FakeProvider:
    def __init__(self):
        self.design_calls = []
        self.registered = []
    async def synthesize_design_pcm(self, *, text, description, guidance_scale=None, seed=None):
        self.design_calls.append({"text": text, "description": description, "seed": seed})
        return (1200).to_bytes(2, "little", signed=True) * int(SAMPLE_RATE * 1.2)
    async def register_voice(self, name, ref_audio_wav, ref_text, description="", metadata=None):
        self.registered.append({"name": name, "metadata": dict(metadata or {})})
        return {"voice_id": str((metadata or {}).get("voice_id") or "upstream_1")}
@pytest.fixture()
def env(tmp_path):
    config = StudioConfig(data_dir=str(tmp_path / "data"), voices_dir=str(tmp_path / "voices"),
                          seed_wavs_dir=str(tmp_path / "seed_wavs"))
    provider = FakeProvider()
    app = create_app(config=config, provider=provider, start_worker=False, desktop_secret=SECRET)
    app.state.cast_store.save_cast(BOOK, [CastEntry(
        name=CHARACTER, gender="M", ageGroup="middle", persona="克制冷静的侦探",
        personaTags=["克制"], timbreTags=["低沉"])])
    return SimpleNamespace(app=app, provider=provider, config=config,
                           headers={"X-Desktop-Secret": SECRET})
def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://studio.test")
def test_llm_analysis_and_graceful_fallback():
    cast = CastEntry(name=CHARACTER, gender="M", ageGroup="middle", persona="克制")
    lines = [{"text": "门外的雨一直没停。"}]
    def handler(request):
        body = json.loads(request.content)
        assert request.url.path.endswith("/chat/completions")
        assert "28-36" in body["messages"][0]["content"]
        content = json.dumps({"suggestedName": "沈砚·定制音色",
            "voiceDescription": "中年男声，音色低沉醇厚，演播克制自然、吐字清晰。",
            "sampleText": NEUTRAL, "gender": "M", "age": "middle", "timbreTags": ["低沉"],
            "personaTags": ["克制"], "genres": ["悬疑"], "rationale": "人设克制"}, ensure_ascii=False)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
    config = StudioConfig(llm_base_url="https://llm.test/v1", llm_api_key="sk-test", llm_model="m")
    result = asyncio.run(analyze_character_for_voice_design(
        CHARACTER, cast_entry=cast, sample_lines=lines, config=config,
        transport=httpx.MockTransport(handler)))
    assert result["usedLlm"] is True and result["sampleText"] == NEUTRAL
    assert result["voiceDescription"] and result["timbreTags"] == ["低沉"]
    offline = asyncio.run(analyze_character_for_voice_design(
        CHARACTER, cast_entry=cast, sample_lines=lines, config=StudioConfig()))
    assert offline["usedLlm"] is False and "有声书" in offline["voiceDescription"]
    assert 28 <= len(offline["sampleText"]) <= 36 and "！" not in offline["sampleText"]
    failed = asyncio.run(analyze_character_for_voice_design(
        CHARACTER, cast_entry=cast, sample_lines=lines, config=config,
        transport=httpx.MockTransport(lambda _request: httpx.Response(500))))
    assert failed["usedLlm"] is False and failed["sampleText"] == offline["sampleText"]
    sloppy = asyncio.run(analyze_character_for_voice_design(
        CHARACTER, cast_entry=cast, sample_lines=lines, config=config,
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(
                {"voiceDescription": "过于浮夸的动漫腔", "sampleText": "太棒了！快走！"},
                ensure_ascii=False)}}]}))))
    assert sloppy["usedLlm"] is True
    assert 28 <= len(sloppy["sampleText"]) <= 36 and "！" not in sloppy["sampleText"]
def test_analyze_persona_endpoint(env):
    async def scenario():
        async with _client(env.app) as client:
            response = await client.post(
                f"/api/desktop/books/{BOOK}/cast/{CHARACTER}/analyze-persona",
                headers=env.headers)
        assert response.status_code == 200
        data = response.json()
        assert data["gender"] == "M" and data["age"] == "middle"
        assert data["usedLlm"] is False and data["suggestedName"].startswith(CHARACTER)
        assert 28 <= len(data["sampleText"]) <= 36
    asyncio.run(scenario())
def test_design_candidates_audio_and_save(env, monkeypatch):
    async def fake_encode(*_args, **_kwargs):
        return b"", SAMPLE_RATE, b"fake-opus"
    monkeypatch.setattr(desktop_api, "_encode_opus", fake_encode)
    async def scenario():
        async with _client(env.app) as client:
            response = await client.post(
                f"/api/desktop/books/{BOOK}/cast/{CHARACTER}/design-by-persona",
                json={}, headers=env.headers)
            assert response.status_code == 200
            payload = response.json()
            candidates = payload["candidates"]
            assert payload["characterName"] == CHARACTER and payload["brief"]["voiceDescription"]
            assert len(candidates) == 3
            ids = [item["previewId"] for item in candidates]
            assert len(set(ids)) == 3 and len({item["seed"] for item in candidates}) == 3
            assert all(item["durationMs"] > 0 and item["cps"] > 0 for item in candidates)
            assert all(item["audioUrl"].endswith("/audio") for item in candidates)
            audio = await client.get(candidates[0]["audioUrl"], headers=env.headers)
            assert audio.status_code == 200 and audio.content[:4] == b"RIFF"
            assert audio.headers["cache-control"] == "no-store"
            invalid = await client.get(
                "/api/desktop/voices/previews/not-a-preview/audio", headers=env.headers)
            missing = await client.get(
                "/api/desktop/voices/previews/preview_000000000000/audio", headers=env.headers)
            assert invalid.status_code == 400 and missing.status_code == 404
            saved = await client.post(
                "/api/desktop/voices/save-preview",
                json={"previewId": ids[0], "name": CHARACTER, "defaultCfg": 3.8},
                headers=env.headers)
        assert saved.status_code == 200 and saved.json()["saved"] is True
        assert env.app.state.voice_store.get_voice(saved.json()["voice_id"]) is not None
    asyncio.run(scenario())
