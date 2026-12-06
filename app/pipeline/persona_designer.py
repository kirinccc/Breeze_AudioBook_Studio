"""Persona-driven voice design with an offline-safe rule-based fallback."""
from __future__ import annotations
import json
import random
import re
from collections.abc import Sequence
from typing import Any
import httpx
from ..config import StudioConfig
from ..store.voice_store import VoiceStore
from . import audio_post
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
_STRONG_WORDS = ("愤怒", "怒吼", "咆哮", "激动", "兴奋", "悲伤", "哭泣", "颤抖",
                 "尖叫", "绝望", "恐惧", "狂喜", "嘶吼", "震怒")
_GENDERS = frozenset({"M", "F", "U"})
_AGES = frozenset({"child", "youth", "adult", "middle", "elder"})
_AGE_LABELS = {"child": "少年", "youth": "青年", "adult": "成年", "middle": "中年", "elder": "老年"}
_DEFAULT_SAMPLE = "他站在窗前沉默了片刻，随后转过身来，语气平稳地说明了自己的想法。"
_SYSTEM_PROMPT = (
    "你是商业有声书/听书团队的资深配音导演。请根据角色人设卡和代表台词，输出克制自然、吐字清晰的商业有声书/听书演播音色描述，"
    "不要二游动漫腔、不要浮夸剧场腔、不要日常路人腔。只输出 JSON 对象，字段为 suggestedName、voiceDescription、sampleText、"
    "gender(M/F/U)、age(child/youth/adult/middle/elder)、timbreTags、personaTags、genres、rationale。"
    "sampleText 必须是 28-36 字的中性平稳陈述句，不含感叹号和强情绪词。"
)
_GENRE_HINTS = {"古风": ("古", "侠", "仙", "玄幻", "武侠", "王朝"),
                "悬疑": ("悬", "案", "侦探", "警", "谜", "凶"),
                "都市": ("都市", "职场", "校园", "言情", "公司"),
                "科幻": ("科幻", "星际", "未来", "机甲"),
                "历史": ("历史", "将军", "皇帝", "战"),
                "轻小说": ("二次元", "动漫", "轻小说")}
_GENDER_ALIASES = {"MALE": "M", "MAN": "M", "男": "M", "男性": "M",
                   "FEMALE": "F", "WOMAN": "F", "女": "F", "女性": "F"}
_AGE_ALIASES = {"儿童": "child", "孩子": "child", "少年": "child", "童声": "child",
                "青年": "youth", "少女": "youth", "young": "youth", "成年": "adult",
                "成人": "adult", "中年": "middle", "middle-aged": "middle",
                "middleaged": "middle", "老年": "elder", "老人": "elder",
                "old": "elder", "senior": "elder"}
def _text(value: Any, default: str = "") -> str:
    return str(value).strip() or default if value is not None else default
def _attr(value: Any, *names: str, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, dict):
        return next((value[n] for n in names if value.get(n) is not None), default)
    for name in names:
        found = getattr(value, name, None)
        if found is not None:
            return found
    return default
def _tags(value: Any) -> list[str]:
    if isinstance(value, str):
        raw = re.split(r"[,，、;；/\s]+", value)
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        return []
    tags: list[str] = []
    for item in raw:
        tag = _text(item)
        if tag and tag not in tags:
            tags.append(tag)
    return tags
def _normalise_gender(value: Any) -> str:
    raw = _text(value).upper()
    return raw if raw in _GENDERS else _GENDER_ALIASES.get(raw, "U")
def _normalise_age(value: Any) -> str:
    raw = _text(value).lower()
    return raw if raw in _AGES else _AGE_ALIASES.get(raw, "adult")
def _is_neutral_sample(text: str) -> bool:
    clean = _text(text)
    if not 28 <= len(clean) <= 36 or "！" in clean or "!" in clean:
        return False
    return not any(word in clean for word in _STRONG_WORDS)
def _infer_genres(*values: Any) -> list[str]:
    haystack = " ".join(_text(value) for value in values)
    for genre, hints in _GENRE_HINTS.items():
        if any(hint in haystack for hint in hints):
            return [genre]
    return ["通用"]
def _rule_based_brief(character_name: str, cast_entry: Any,
                      sample_lines: Sequence[dict[str, Any]]) -> dict[str, Any]:
    name = _text(character_name) or _text(_attr(cast_entry, "name"), "角色")
    gender = _normalise_gender(_attr(cast_entry, "gender"))
    age = _normalise_age(_attr(cast_entry, "ageGroup", "age_group", "age"))
    persona = _text(_attr(cast_entry, "persona", "description"))
    persona_tags = _tags(_attr(cast_entry, "personaTags", "persona_tags"))
    timbre_tags = _tags(_attr(cast_entry, "timbreTags", "timbre_tags"))
    if not timbre_tags:
        timbre_tags = (["低沉", "醇厚"] if gender == "M" else
                       ["清亮", "温润"] if gender == "F" else ["自然", "圆润"])
    persona_bits = persona or "、".join(persona_tags[:3]) or "沉稳克制"
    voice_label = "男声" if gender == "M" else ("女声" if gender == "F" else "中性声线")
    description = (f"{_AGE_LABELS[age]}{voice_label}，音色{'、'.join(timbre_tags[:3])}，"
                   f"人物气质{persona_bits}；演播克制自然、吐字清晰，"
                   "适合商业有声书与听书，避免二游动漫腔、浮夸剧场腔和日常路人腔。")
    dialogue = " ".join(_text(line.get("text")) for line in sample_lines
                        if isinstance(line, dict))
    return {"suggestedName": f"{name}·人设音色", "voiceDescription": description,
            "sampleText": _DEFAULT_SAMPLE, "gender": gender, "age": age,
            "timbreTags": timbre_tags[:4], "personaTags": persona_tags[:4],
            "genres": _infer_genres(persona, dialogue, *persona_tags),
            "rationale": "未调用 LLM，按角色卡片的性别、年龄段、人设与音色标签规则生成。",
            "usedLlm": False}
def _build_user_prompt(character_name: str, cast_entry: Any,
                       sample_lines: Sequence[dict[str, Any]]) -> str:
    fallback = _rule_based_brief(character_name, cast_entry, sample_lines)
    lines = [f"角色：{_text(character_name)}"]
    for label, value in (("性别", fallback["gender"]), ("年龄段", fallback["age"]),
                         ("人设", _text(_attr(cast_entry, "persona"))),
                         ("人设标签", "、".join(_tags(_attr(cast_entry, "personaTags", "persona_tags")))),
                         ("音色标签", "、".join(_tags(_attr(cast_entry, "timbreTags", "timbre_tags"))))):
        if value:
            lines.append(f"{label}：{value}")
    utterances = [_text(line.get("text")) for line in sample_lines if isinstance(line, dict)]
    utterances = [line for line in utterances if line][:6]
    if utterances:
        lines.append("代表台词：")
        lines.extend(f"{index}. {line}" for index, line in enumerate(utterances, 1))
    lines.append("请输出符合约束的 JSON。")
    return "\n".join(lines)
def _strip_fences(content: str) -> str:
    clean = content.strip()
    if clean.startswith("```"):
        clean = re.sub(r"^```(?:json)?\s*", "", clean, flags=re.IGNORECASE)
        clean = re.sub(r"\s*```$", "", clean)
    return clean.strip()
async def _call_llm(prompt: str, config: StudioConfig,
                    transport: httpx.AsyncBaseTransport | None) -> dict[str, Any]:
    base_url = _text(config.llm_base_url).rstrip("/")
    api_key = _text(config.llm_api_key)
    if not base_url or not api_key:
        raise ValueError("LLM is not configured")
    try:
        timeout = float(config.llm_timeout_sec or 30.0)
    except (TypeError, ValueError):
        timeout = 30.0
    payload = {"model": _text(config.llm_model, "gpt-4o-mini"), "temperature": 0.3,
               "response_format": {"type": "json_object"},
               "messages": [{"role": "system", "content": _SYSTEM_PROMPT},
                            {"role": "user", "content": prompt}]}
    kwargs: dict[str, Any] = {"timeout": max(timeout, 1.0), "trust_env": False}
    if transport is not None:
        kwargs["transport"] = transport
    async with httpx.AsyncClient(**kwargs) as client:
        response = await client.post(
            f"{base_url}/chat/completions", json=payload,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
        response.raise_for_status()
        data = response.json()
    content = data["choices"][0]["message"]["content"]
    if not isinstance(content, str):
        raise ValueError("LLM content is not text")
    cleaned = _strip_fences(content)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("LLM content has no JSON object")
    parsed = json.loads(cleaned[start:end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("LLM content is not a JSON object")
    return parsed
def _merge_llm(parsed: dict[str, Any], fallback: dict[str, Any]) -> dict[str, Any]:
    description = _text(parsed.get("voiceDescription"))
    if not description:
        raise ValueError("LLM omitted voiceDescription")
    sample_text = _text(parsed.get("sampleText"))
    if not _is_neutral_sample(sample_text):
        sample_text = _DEFAULT_SAMPLE
    return {"suggestedName": _text(parsed.get("suggestedName"), fallback["suggestedName"]),
            "voiceDescription": description, "sampleText": sample_text,
            "gender": _normalise_gender(parsed.get("gender") or fallback["gender"]),
            "age": _normalise_age(parsed.get("age") or fallback["age"]),
            "timbreTags": _tags(parsed.get("timbreTags")) or fallback["timbreTags"],
            "personaTags": _tags(parsed.get("personaTags")) or fallback["personaTags"],
            "genres": _tags(parsed.get("genres")) or fallback["genres"],
            "rationale": _text(parsed.get("rationale"), "由 LLM 依据角色人设与代表台词生成。")[:300],
            "usedLlm": True}
async def analyze_character_for_voice_design(
    character_name: str, *, cast_entry: Any | None,
    sample_lines: Sequence[dict[str, Any]], config: StudioConfig,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Analyze a character; any LLM failure degrades to the offline brief."""
    fallback = _rule_based_brief(character_name, cast_entry, sample_lines)
    if not _text(config.llm_base_url) or not _text(config.llm_api_key):
        return fallback
    try:
        prompt = _build_user_prompt(character_name, cast_entry, sample_lines)
        return _merge_llm(await _call_llm(prompt, config, transport), fallback)
    except Exception:  # noqa: BLE001 - offline fallback is the contract
        return fallback
async def _design_pcm(provider: Any, text: str, description: str,
                      cfg_scale: float, seed: int) -> bytes:
    try:
        return await provider.synthesize_design_pcm(
            text=text, description=description, guidance_scale=cfg_scale, seed=seed)
    except TypeError:
        # The bundled providers expose ``voice_description``/``cfg_scale``.
        return await provider.synthesize_design_pcm(
            text=text, voice_description=description, cfg_scale=cfg_scale, seed=seed)
async def generate_persona_voice_candidates(
    provider: Any, voice_store: VoiceStore, *, voice_description: str, sample_text: str,
    gender: str = "U", age: str = "adult", count: int = 3,
    cfg_scale: float = 3.8, seeds: Sequence[int] | None = None,
) -> list[dict[str, Any]]:
    """Render up to four seeded preview WAVs for a persona brief."""
    try:
        limit = max(1, min(int(count), 4))
    except (TypeError, ValueError):
        limit = 3
    rng = random.SystemRandom()
    if seeds is None:
        selected_seeds = rng.sample(range(1, 2**31 - 1), limit)
    else:
        selected_seeds = [int(seed) for seed in seeds][:limit] or rng.sample(
            range(1, 2**31 - 1), limit)
    han_count = len(_HAN_RE.findall(sample_text))
    candidates: list[dict[str, Any]] = []
    errors: list[str] = []
    for seed in selected_seeds:
        try:
            raw = await _design_pcm(provider, sample_text, voice_description, cfg_scale, seed)
            pcm, rate = audio_post.strip_wav_header_if_needed(raw, audio_post.SAMPLE_RATE)
            clean = audio_post.preprocess_pcm_in_memory(pcm, rate)
            preview_id = voice_store.create_preview(
                audio_post.pcm_to_wav_bytes(clean, rate), transcript=sample_text,
                metadata={"voice_description": voice_description, "gender": gender,
                          "age": age, "seed": seed, "guidance_scale": cfg_scale})
            duration_ms = audio_post.pcm_duration_ms(clean, rate)
            cps = round(han_count / (duration_ms / 1000.0), 2) if duration_ms else 0.0
            candidates.append({"previewId": preview_id, "seed": seed,
                               "durationMs": duration_ms, "cps": cps,
                               "audioUrl": f"/api/desktop/voices/previews/{preview_id}/audio"})
        except Exception as exc:  # noqa: BLE001 - one bad seed must not kill all
            errors.append(str(exc))
    if not candidates:
        raise RuntimeError(
            f"Voice design failed for all candidates: {errors[-1] if errors else 'no seeds'}")
    return candidates
__all__ = ["analyze_character_for_voice_design", "generate_persona_voice_candidates"]
