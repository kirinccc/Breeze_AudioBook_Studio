"""Chapter director: rule-based casting with an optional LLM refinement pass."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from ..config import StudioConfig
from ..schemas import CastEntry, VoiceProfile
from .splitter import (
    DirectedSpan,
    IntactSpan,
    OFFICIAL_VOCAL_TAGS,
    extract_intact_spans,
    normalize_paragraphs,
    sanitize_vocal_tag,
)

logger = logging.getLogger("breeze_studio.director")

NARRATOR = "旁白"
GENERIC_SPEAKER = "人物对白"

_OPENING_QUOTES = frozenset("“「『")
_CLOSING_QUOTES = frozenset("”」』")
_NARRATOR_MODES = {"single_narrator", "single", "narrator", "story"}

_FEMALE_EN_RE = re.compile(r"\b(?:female|woman|girl|lady)\b", re.I)
_MALE_EN_RE = re.compile(r"\b(?:male|man|boy|gentleman)\b", re.I)

_STYLE_INSTRUCTIONS = {
    "default": "",
    "suspense": "语调低沉克制，节奏沉稳，略带悬疑张力。",
    "xianxia": "温润沉稳的说书人语气，咬字清晰，古韵悠长。",
    "lively": "语气轻松自然，富有生机与亲和力。",
    "bedtime": "声音轻柔舒缓，语速略慢，温暖平静。",
}

_FEMALE_CUES = (
    "她",
    "少女",
    "女子",
    "姑娘",
    "妇人",
    "美妇",
    "师姐",
    "师妹",
    "公主",
    "小姐",
    "娘",
    "妈",
    "姐",
    "女帝",
    "仙子",
    "丫鬟",
)

_MALE_CUES = (
    "他",
    "少年",
    "青年",
    "男子",
    "大汉",
    "壮汉",
    "老夫",
    "师兄",
    "师弟",
    "公子",
    "少爷",
    "爹",
    "爸",
    "哥",
    "老者",
    "长老",
)

_ELDER_CUES = (
    "老者",
    "老人",
    "老道",
    "老妪",
    "长老",
    "老夫",
    "老太",
    "太奶",
    "老爷子",
    "沧桑",
)

_YOUTH_CUES = ("少年", "少女", "青年", "孩童", "孩子", "小童", "丫头", "少年郎")

# Verbs/prepositions that turn a following pronoun into an object ("看着她"),
# i.e. the pronoun describes somebody else instead of the speaker.
_OBJECT_PRONOUN_RE = re.compile(
    r"(?:看|望|向|对|朝|给|把|被|同|和|跟|替|冲|问|答)(?:了|过|着)?\s*(?:她|他)"
)

# (keywords, instruction, official vocal tag)
_EMOTION_CUES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (
        ("嗤笑", "冷笑", "嘲讽", "讥笑"),
        "语气带着一丝冷意与嘲讽，略显不屑。",
        "[笑]",
    ),
    (("轻笑", "浅笑", "失笑", "微笑", "笑道"), "语气温和带笑，轻松自然。", "[笑]"),
    (
        ("叹了口气", "长叹", "轻叹", "叹息", "叹道", "幽幽一叹"),
        "语气低缓，略带无奈与叹息。",
        "[叹气]",
    ),
    (
        ("怒道", "怒吼", "暴喝", "喝道", "咆哮", "咬牙"),
        "情绪激动愤怒，语气强硬有力。",
        "",
    ),
    (("低声", "轻声", "耳语", "呢喃", "喃喃"), "压低声音轻声诉说，节奏缓慢。", ""),
    (("颤声", "惊恐", "骇然", "咽了口唾沫"), "声音微微发颤，带着紧张与惊慌。", ""),
    (("淡淡", "平静", "面无表情"), "语调平缓克制，冷静沉稳。", ""),
)

_SPEECH_VERB_RE = re.compile(
    r"([\u4e00-\u9fa5]{1,8}?)"
    r"(?:缓缓|轻轻|淡淡|冷冷|沉声|低声|大声|怒声|笑着|冷笑|嗤笑|咬牙|忍不住|突然|连忙|忙)?"
    r"(?:说道|笑道|怒道|叹道|喝道|问道|答道|回道|回答|反问|追问|低声道|沉声道|"
    r"冷笑道|嗤笑道|淡淡道|轻声道|朗声道|高声道|开口道|喃喃道|冷哼道|沉吟道|"
    r"轻语|低语|喊道|叫道|叹了口气|冷笑一声|嗤笑一声|微微一笑|"
    r"叹息道|叹息|道|说|问|喊|喝)"
)

_INVALID_SPEAKERS = {
    "旁白",
    "叙述",
    "叙述者",
    "作者",
    "未知",
    "匿名",
    "众人",
    "大家",
    "有人",
    "某人",
    "两人",
    "二人",
    "众人齐声",
    "他",
    "她",
    "它",
    "我",
    "你",
    "他们",
    "她们",
    "男人",
    "女人",
    "男子",
    "女子",
    "少年",
    "少女",
    "老者",
    "老人",
    "孩童",
    "青年",
    "大汉",
    "壮汉",
    "妇人",
    "路人",
    "声音",
    "男声",
    "女声",
    "心声",
    "人物对白",
    "对白",
}

_SPEECH_VERB_SUFFIXES = (
    "说道",
    "笑道",
    "怒道",
    "叹道",
    "喝道",
    "问道",
    "答道",
    "回道",
    "回答",
    "反问",
    "追问",
    "轻语",
    "冷哼",
    "沉吟",
    "冷笑",
    "开口",
    "低语",
    "喃喃",
)

_NON_NAME_FRAGMENTS = (
    "的",
    "用",
    "着",
    "了",
    "把",
    "被",
    "在",
    "从",
    "向",
    "对",
    "口音",
    "语气",
    "神色",
    "表情",
    "声音",
    "电视",
    "广播",
    "手机",
    "内心",
    "心里",
)

_DIALECT_KEYWORDS = (
    "口音",
    "方言",
    "关中",
    "海派",
    "秦川",
    "京巷",
    "海岛",
    "蜀地",
    "中原",
    "东北",
    "上海",
    "陕西",
    "四川",
    "河南",
    "广东",
    "台湾",
    "北京",
    "吴语",
    "粤语",
    "闽南",
    "川间",
    "豫里",
)

_PERSONA_TRAITS: tuple[tuple[str, ...], ...] = (
    ("清冷", "冷静", "疏离", "强势", "御姐", "冷峻", "高冷"),
    ("温柔", "亲切", "暖", "柔和", "关怀", "邻家"),
    ("活泼", "机灵", "俏皮", "甜", "少女", "迷糊", "奶气", "元气"),
    ("沉稳", "稳重", "低沉", "成熟", "儒雅", "厚实"),
    ("苍老", "老者", "长者", "大爷", "老叟", "老爷子"),
    ("系统", "机械", "电子", "理性", "客服", "助手"),
)

_CAST_SNAKE_ALIASES = {
    "voiceId": "voice_id",
    "voiceName": "voice_name",
    "lockedByUser": "locked_by_user",
    "lineCount": "line_count",
    "lastSeenChapterIndex": "last_seen_chapter_index",
    "ageGroup": "age_group",
}


# ---------------------------------------------------------------------------
# Small coercion helpers
# ---------------------------------------------------------------------------
def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _attr(obj: Any, *names: str, default: Any = "") -> Any:
    """Read the first present attribute/key from an object or mapping."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        lowered = {str(key).lower(): value for key, value in obj.items()}
        for name in names:
            key = name.lower()
            if key in lowered and lowered[key] is not None:
                return lowered[key]
        return default
    for name in names:
        try:
            if hasattr(obj, name):
                value = getattr(obj, name)
                if value is not None:
                    return value
        except Exception:  # pragma: no cover - defensive
            continue
    extra = getattr(obj, "model_extra", None)
    if isinstance(extra, Mapping):
        for name in names:
            if name in extra and extra[name] is not None:
                return extra[name]
    return default


def _normalize_gender(value: Any) -> str:
    text = _as_str(value).upper()
    if text in {"M", "MALE", "MAN", "男", "男声", "男性"}:
        return "M"
    if text in {"F", "FEMALE", "WOMAN", "女", "女声", "女性"}:
        return "F"
    return "U"


def _normalize_age(value: Any) -> str:
    text = _as_str(value).lower()
    if text in {"elder", "old", "senior", "老年", "长者", "老人"}:
        return "elder"
    if text in {"youth", "young", "teen", "少年", "青年", "少女"}:
        return "youth"
    if text in {"adult", "mature", "成年", "中年"}:
        return "adult"
    return ""


def _classify_voice_text(name: str, description: str) -> tuple[str, str, bool]:
    """Port of the Android ``classifyVoice`` heuristics."""
    text = f"{name} {description}".lower()
    is_female = any(
        cue in text
        for cue in (
            "女声",
            "女性",
            "少女",
            "御姐",
            "小姐",
            "女侠",
            "姑娘",
            "妇人",
            "老娘",
            "娘子",
            "猫娘",
            "师姐",
            "姐姐",
            "大姐",
            "姐儿",
        )
    ) or bool(_FEMALE_EN_RE.search(text))
    is_male = any(
        cue in text
        for cue in (
            "男声",
            "男性",
            "少年",
            "大叔",
            "先生",
            "老爸",
            "老叟",
            "书生",
            "老者",
            "男主",
        )
    ) or bool(_MALE_EN_RE.search(text))
    is_elder = any(
        cue in text
        for cue in (
            "elder",
            "old",
            "senior",
            "grand",
            "老者",
            "老人",
            "沧桑",
            "长老",
            "老叟",
            "七十",
            "六十",
            "五十八",
            "五十",
            "微哑",
            "稍哑",
        )
    )
    is_youth = any(
        cue in text
        for cue in (
            "young",
            "youth",
            "teen",
            "少女",
            "少年",
            "清亮",
            "活泼",
            "二十",
            "机灵",
            "迷糊",
            "青春",
        )
    )
    is_narrator = any(
        cue in text
        for cue in (
            "narrator",
            "story",
            "audiobook",
            "旁白",
            "说书",
            "播音",
            "纪录片",
            "书灯",
            "深思",
            "低中音",
            "沉稳",
            "儒雅书生",
        )
    )
    if is_female and not is_male:
        gender = "F"
    elif is_male and not is_female:
        gender = "M"
    else:
        gender = "U"
    if is_elder:
        age = "elder"
    elif is_youth:
        age = "youth"
    else:
        age = "adult"
    return gender, age, is_narrator


def _is_regional_dialect(name: str, description: str) -> bool:
    text = f"{name} {description}"
    return any(keyword in text for keyword in _DIALECT_KEYWORDS)


def _utf16_to_index(text: str, offset: int) -> int:
    """Convert a UTF-16 code-unit offset back to a Python string index."""
    if offset <= 0 or not text:
        return 0
    accumulated = 0
    for index, char in enumerate(text):
        if accumulated >= offset:
            return index
        accumulated += 2 if ord(char) > 0xFFFF else 1
        if accumulated > offset:
            return index
    return len(text)


def sanitize_character_name(raw: Any) -> str | None:
    """Return a plausible character name or ``None`` for pronouns/fragments."""
    if raw is None:
        return None
    cleaned = str(raw).strip().strip(
        '"“”「」『』：:，,。. \t()（）'
    )
    if not (1 <= len(cleaned) <= 5):
        return None
    if cleaned in _INVALID_SPEAKERS:
        return None
    if any(cleaned.endswith(suffix) for suffix in _SPEECH_VERB_SUFFIXES):
        return None
    if any(fragment in cleaned for fragment in _NON_NAME_FRAGMENTS):
        return None
    if not any(char.isalpha() for char in cleaned):
        return None
    return cleaned


def _leading_vocal_tag(text: str) -> str:
    if not text:
        return ""
    inner = text
    while inner and inner[0] in _OPENING_QUOTES:
        inner = inner[1:]
    stripped = inner.lstrip()
    for tag in OFFICIAL_VOCAL_TAGS:
        if stripped.startswith(tag):
            return tag
    match = re.match(r"(\[[^\]\n]{1,8}\])", stripped)
    if match:
        return sanitize_vocal_tag(match.group(1))
    return ""


def _find_gender_cue(
    text: str,
    cue: str,
    *,
    from_right: bool,
    blocked: frozenset[int],
) -> int:
    """Return the nearest usable cue position in the requested direction."""
    if from_right:
        end = len(text)
        while True:
            position = text.rfind(cue, 0, end)
            if position < 0:
                return -1
            if position not in blocked:
                return position
            end = position
    start = 0
    while True:
        position = text.find(cue, start)
        if position < 0:
            return -1
        if position not in blocked:
            return position
        start = position + 1


def _infer_gender_from_edge(
    text: str,
    *,
    from_right: bool,
    ignore_object_pronouns: bool = False,
) -> str:
    """Infer gender from the nearest cue on one side of a quote.

    ``before`` context must be scanned right-to-left (closest to the quote
    wins) while ``after`` context is scanned left-to-right.  Object pronouns
    such as ``看着她`` point at somebody else and can be ignored on the
    speaker side when an explicit speaker was already recognised.
    """
    if not text:
        return "U"
    blocked: frozenset[int] = frozenset()
    if ignore_object_pronouns:
        blocked = frozenset(
            match.end() - 1 for match in _OBJECT_PRONOUN_RE.finditer(text)
        )
    best_position = -1
    best_gender = "U"
    for gender, cues in (("F", _FEMALE_CUES), ("M", _MALE_CUES)):
        for cue in cues:
            position = _find_gender_cue(
                text, cue, from_right=from_right, blocked=blocked
            )
            if position < 0:
                continue
            if best_position < 0 or (
                position > best_position if from_right else position < best_position
            ):
                best_position = position
                best_gender = gender
    return best_gender


def _infer_gender_from_text(text: str) -> str:
    """Backward-compatible helper: nearest cue scanning from the right."""
    return _infer_gender_from_edge(text, from_right=True)


def _infer_age_from_text(text: str) -> str:
    if not text:
        return "adult"
    if any(cue in text for cue in _ELDER_CUES):
        return "elder"
    if any(cue in text for cue in _YOUTH_CUES):
        return "youth"
    return "adult"


def _infer_emotion_from_text(text: str) -> tuple[str, str]:
    for keywords, instruction, vocal_tag in _EMOTION_CUES:
        if any(keyword in text for keyword in keywords):
            return instruction, vocal_tag
    return "", ""


# At most this many characters are described to the LLM; the full cast is
# still handed to ``_resolve_all`` so inactive characters are never dropped.
_MAX_LLM_CAST = 24
_RECENT_CHAPTER_WINDOW = 5

_GENDER_LABELS = {"M": "男", "F": "女", "U": "中性"}
_AGE_LABELS = {"youth": "青年", "adult": "成年", "elder": "老年"}


def _format_known_character(entry: CastEntry) -> str:
    """Render one cast entry as compact prompt context."""
    details: list[str] = []
    gender = _GENDER_LABELS.get(_normalize_gender(entry.gender))
    if gender:
        details.append(gender)
    age_group = (entry.ageGroup or "").strip()
    age = _AGE_LABELS.get(age_group.lower(), age_group)
    if age:
        details.append(age)
    persona = _as_str(entry.persona)
    if persona:
        details.append(persona)
    binding: list[str] = []
    voice_id = _as_str(entry.voice_id)
    if voice_id:
        binding.append(f"已绑:{voice_id}")
    aliases = [str(alias).strip() for alias in entry.aliases if str(alias).strip()]
    if aliases:
        binding.append("别名:" + "、".join(aliases))
    if binding:
        details.append("，".join(binding))
    if not details:
        return entry.name
    return f"{entry.name}({'/'.join(details)})"


def _select_active_cast(
    cast: Sequence[CastEntry],
    chapter_index: int,
    body_text: str,
) -> list[CastEntry]:
    """Return the most relevant cast entries for the LLM prompt.

    A character stays relevant when it is locked by the user, was seen within
    the last few chapters, or is explicitly named in the current chapter.
    Only the prompt is trimmed; the caller keeps the full ``cast`` list.
    """
    text = body_text or ""
    scored: list[tuple[int, int, CastEntry]] = []
    for order, entry in enumerate(cast):
        if not entry.name:
            continue
        gap = chapter_index - entry.lastSeenChapterIndex
        recent = gap <= _RECENT_CHAPTER_WINDOW
        mentioned = entry.name in text or any(
            alias and alias in text for alias in entry.aliases
        )
        if not (entry.lockedByUser or recent or mentioned):
            continue
        score = 0
        if entry.lockedByUser:
            score += 1000
        if mentioned:
            score += 100
        if recent:
            score += max(0, 50 - max(gap, 0))
        scored.append((-score, order, entry))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [entry for _score, _order, entry in scored[:_MAX_LLM_CAST]]


def _coerce_pause_ms(value: Any) -> int | None:
    """Coerce an LLM pause hint into ``80..1200`` milliseconds."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return max(80, min(1200, number))


def _infer_narration_pause(text: str, paragraph_tail: bool) -> int:
    """Pick a natural narration pause for the rule-based pass."""
    stripped = (text or "").rstrip()
    if stripped and stripped[-1] in "。！？!?…":
        return 320 if paragraph_tail else 220
    if stripped and stripped[-1] in "；;，,、：:":
        return 140
    return 180 if paragraph_tail else 120


# ---------------------------------------------------------------------------
# Voice / cast normalisation
# ---------------------------------------------------------------------------
@dataclass
class _VoiceInfo:
    voice_id: str
    name: str
    gender: str = "U"
    age_group: str = "adult"
    description: str = ""
    voice_type: str = "personal"
    order: int = 0
    narrator_like: bool = False


def _coerce_voice(raw: Any, index: int = 0) -> _VoiceInfo | None:
    voice_id = _as_str(_attr(raw, "voice_id", "voiceId", "id"))
    if not voice_id:
        return None
    name = _as_str(_attr(raw, "name", "voice_name", "voiceName"), voice_id)
    description = _as_str(_attr(raw, "description", "desc"))
    voice_type = _as_str(
        _attr(raw, "voice_type", "voiceType", "category", "type"), "personal"
    )
    raw_gender = _attr(raw, "gender", "gender_hint", "genderHint", default=None)
    raw_age = _attr(raw, "ageGroup", "age_group", "age", default=None)
    classified_gender, classified_age, narrator_like = _classify_voice_text(
        name, description
    )
    gender = _normalize_gender(raw_gender)
    if gender == "U" and classified_gender != "U":
        gender = classified_gender
    age = _normalize_age(raw_age)
    if not age:
        age = classified_age
    return _VoiceInfo(
        voice_id=voice_id,
        name=name,
        gender=gender,
        age_group=age,
        description=description,
        voice_type=voice_type,
        order=index,
        narrator_like=narrator_like,
    )


def _coerce_cast(raw: Any) -> CastEntry | None:
    if raw is None:
        return None
    if isinstance(raw, CastEntry):
        return raw.model_copy(deep=True)
    values: dict[str, Any] = {}
    for field_name in CastEntry.model_fields:
        snake = _CAST_SNAKE_ALIASES.get(field_name)
        if snake:
            value = _attr(raw, field_name, snake, default=None)
        else:
            value = _attr(raw, field_name, default=None)
        if value is not None:
            values[field_name] = value
    if not values.get("name"):
        return None
    aliases = values.get("aliases")
    if aliases is None:
        values["aliases"] = []
    else:
        values["aliases"] = [str(alias) for alias in aliases if str(alias).strip()]
    try:
        return CastEntry(**values)
    except Exception:  # pragma: no cover - malformed caller data
        return None


def _find_cast_index(entries: Sequence[CastEntry], name: str) -> int:
    target = (name or "").strip()
    if not target:
        return -1
    for index, entry in enumerate(entries):
        if entry.name == target:
            return index
        if target in entry.aliases:
            return index
    folded = target.casefold()
    for index, entry in enumerate(entries):
        if entry.name.casefold() == folded:
            return index
        if any(alias.casefold() == folded for alias in entry.aliases):
            return index
    return -1


def _lookup_default(defaults: Mapping[str, Any], keys: Sequence[str]) -> str:
    if not defaults:
        return ""
    lowered = {str(key).strip().lower(): value for key, value in defaults.items()}
    for key in keys:
        for candidate in (key, key.lower()):
            if candidate in defaults:
                value = _as_str(defaults[candidate])
                if value:
                    return value
        value = _as_str(lowered.get(key.lower()))
        if value:
            return value
    return ""


def _voice_by_id(voices: Sequence[_VoiceInfo], voice_id: str) -> _VoiceInfo | None:
    target = (voice_id or "").strip()
    if not target:
        return None
    for voice in voices:
        if voice.voice_id == target:
            return voice
    return None


def _gender_compatible(
    voice_gender: str, desired: str, *, allow_unknown: bool = False
) -> bool:
    if desired not in {"M", "F"}:
        return True
    if voice_gender == desired:
        return True
    return bool(allow_unknown and voice_gender == "U")


# ---------------------------------------------------------------------------
# Chapter-level voting (Pass 1)
# ---------------------------------------------------------------------------
_VOTE_WEIGHT_LLM = 2
_VOTE_WEIGHT_RULE = 1


def _vote_weight(index: int, llm_indices: set[int]) -> int:
    return _VOTE_WEIGHT_LLM if index in llm_indices else _VOTE_WEIGHT_RULE


def _vote_chapter_gender(
    members: Sequence[tuple[int, DirectedSpan]],
    llm_indices: set[int],
) -> tuple[str, dict[str, int]]:
    """Return the strictly dominant chapter gender and its vote counts."""
    votes = {"M": 0, "F": 0}
    for index, span in members:
        gender = _normalize_gender(span.gender)
        if gender in votes:
            votes[gender] += _vote_weight(index, llm_indices)
    if votes["M"] > votes["F"]:
        return "M", votes
    if votes["F"] > votes["M"]:
        return "F", votes
    return "U", votes


def _vote_chapter_age(
    members: Sequence[tuple[int, DirectedSpan]],
    llm_indices: set[int],
) -> str:
    votes = {"elder": 0, "youth": 0}
    for index, span in members:
        age_group = _normalize_age(span.age_group)
        if age_group in votes:
            votes[age_group] += _vote_weight(index, llm_indices)
    if votes["elder"] > votes["youth"]:
        return "elder"
    if votes["youth"] > votes["elder"]:
        return "youth"
    return ""


def _vote_chapter_persona(members: Sequence[tuple[int, DirectedSpan]]) -> str:
    counts: dict[str, int] = {}
    for _index, span in members:
        persona = _as_str(span.persona)
        if persona:
            counts[persona] = counts.get(persona, 0) + 1
    if not counts:
        return ""
    return max(counts, key=counts.get)


def _vote_suggested_voice(
    members: Sequence[tuple[int, DirectedSpan]],
    voices: Sequence[_VoiceInfo],
    narrator_id: str,
) -> str:
    valid = {
        voice.voice_id
        for voice in voices
        if voice.voice_id and voice.voice_id != narrator_id
    }
    counts: dict[str, int] = {}
    for _index, span in members:
        suggested = _as_str(span.voice_id)
        if suggested and suggested in valid:
            counts[suggested] = counts.get(suggested, 0) + 1
    if not counts:
        return ""
    return max(counts, key=counts.get)


# ---------------------------------------------------------------------------
# Director
# ---------------------------------------------------------------------------
class ChapterDirector:
    """Annotate intact spans and resolve a persistent character cast."""

    def __init__(
        self,
        config: StudioConfig | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config or StudioConfig()
        self._http_client = http_client
        self._batch_http_client: httpx.AsyncClient | None = None
        self.last_director_mode = "rule_only"
        self._llm_success_windows = 0
        self._llm_total_windows = 0
        self._llm_dialogue_indices: set[int] = set()

    # -- public API -----------------------------------------------------
    async def direct_chapter(
        self,
        paragraphs: list[str] | None = None,
        chapter_title: str = "",
        available_voices: Sequence[Any] | None = None,
        book_cast: Sequence[Any] | None = None,
        default_voices: Mapping[str, str] | None = None,
        *,
        spans: Sequence[IntactSpan] | None = None,
        chapter_index: int = 0,
        chapter_url: str = "",
        book_url: str = "",
        book_hash: str = "",
        style_preset: str = "default",
        drama_mode: str = "ai_director",
        narrator_voice_id: str = "",
        narrator_voice_name: str = "",
        known_characters: Sequence[str] | None = None,
        includes_title: bool = False,
        prev_tail_paragraphs: Sequence[str] | None = None,
        **kwargs: Any,
    ) -> tuple[list[DirectedSpan], list[CastEntry]]:
        """Direction entry point.

        Returns annotated spans in reading order together with the updated
        cast list.  Any LLM failure is swallowed so rule-based casting remains
        available at all times.
        """
        if paragraphs is None:
            paragraphs = kwargs.pop("chapter_paragraphs", None)
        if spans is None:
            spans = kwargs.pop("intact_spans", None)
        if available_voices is None:
            available_voices = kwargs.pop("voices", None)
        if book_cast is None:
            book_cast = kwargs.pop("cast", None)
        if default_voices is None:
            default_voices = kwargs.pop("defaultVoices", None)
        if prev_tail_paragraphs is None:
            prev_tail_paragraphs = kwargs.pop("prevTailParagraphs", None)
        chapter_title = _as_str(
            kwargs.pop("chapterTitle", chapter_title) if chapter_title else chapter_title
        )
        chapter_index = int(kwargs.pop("chapterIndex", chapter_index) or 0)
        style_preset = _as_str(kwargs.pop("stylePreset", style_preset), "default")
        drama_mode = _as_str(kwargs.pop("dramaMode", drama_mode), "ai_director")

        normalized = normalize_paragraphs(paragraphs or [])
        intact = list(spans) if spans is not None else extract_intact_spans(normalized)

        self.last_director_mode = "rule_only"
        self._llm_success_windows = 0
        self._llm_total_windows = 0
        self._llm_dialogue_indices = set()

        cast: list[CastEntry] = []
        for raw in book_cast or []:
            entry = _coerce_cast(raw)
            if entry is not None:
                cast.append(entry)
        voices: list[_VoiceInfo] = []
        for index, raw in enumerate(available_voices or []):
            voice = _coerce_voice(raw, index)
            if voice is not None:
                voices.append(voice)
        defaults = dict(default_voices or {})

        annotated = [
            self._annotate_span(span, normalized, cast, style_preset, drama_mode)
            for span in intact
        ]

        if self._llm_configured() and annotated and drama_mode not in _NARRATOR_MODES:
            try:
                await self._refine_with_llm(
                    annotated,
                    cast,
                    voices,
                    prev_tail_paragraphs=prev_tail_paragraphs,
                    chapter_index=chapter_index,
                    body_text="\n".join(normalized),
                    narrator_voice_id=narrator_voice_id,
                    narrator_voice_name=narrator_voice_name,
                    defaults=defaults,
                )
            except Exception as exc:  # pragma: no cover - never break a job
                logger.warning(
                    "LLM director failed for chapter %s: %s",
                    chapter_index,
                    exc,
                    exc_info=True,
                )
                self.last_director_mode = "rule_fallback"
            else:
                total_windows = self._llm_total_windows
                success_windows = self._llm_success_windows
                if total_windows <= 0:
                    self.last_director_mode = "rule_only"
                elif success_windows >= total_windows:
                    self.last_director_mode = "llm"
                elif success_windows > 0:
                    self.last_director_mode = "llm_partial"
                else:
                    self.last_director_mode = "rule_fallback"

        self._resolve_all(
            annotated,
            cast,
            voices,
            defaults,
            chapter_index=chapter_index,
            narrator_voice_id=narrator_voice_id,
            narrator_voice_name=narrator_voice_name,
            known_characters=known_characters,
        )
        return annotated, cast

    # -- rule pass ------------------------------------------------------
    def _annotate_span(
        self,
        span: IntactSpan,
        paragraphs: Sequence[str],
        cast: Sequence[CastEntry],
        style_preset: str,
        drama_mode: str,
    ) -> DirectedSpan:
        style = _STYLE_INSTRUCTIONS.get(
            (style_preset or "default").strip().lower(), ""
        )
        is_dialogue = bool(span.is_dialogue)
        if drama_mode in _NARRATOR_MODES:
            is_dialogue = False

        paragraph = ""
        if 0 <= span.paragraph_index < len(paragraphs):
            paragraph = paragraphs[span.paragraph_index]

        if not is_dialogue:
            close_index = _utf16_to_index(paragraph, span.close_end_utf16)
            paragraph_tail = not paragraph[close_index:].strip()
            inferred_emotion, cue_tag = _infer_emotion_from_text(span.text)
            return DirectedSpan(
                paragraph_index=span.paragraph_index,
                text=span.text,
                is_dialogue=False,
                open_offset_utf16=span.open_offset_utf16,
                inner_start_utf16=span.inner_start_utf16,
                inner_end_utf16=span.inner_end_utf16,
                close_end_utf16=span.close_end_utf16,
                speaker=NARRATOR,
                gender="U",
                age_group="adult",
                emotion=style or inferred_emotion,
                vocal_tag=_leading_vocal_tag(span.text) or cue_tag,
                pause_after_ms=_infer_narration_pause(span.text, paragraph_tail),
                seed=42,
            )

        open_index = _utf16_to_index(paragraph, span.open_offset_utf16)
        close_index = _utf16_to_index(paragraph, span.close_end_utf16)
        before = paragraph[max(0, open_index - 45) : open_index]
        after = paragraph[close_index : close_index + 26]
        combined = f"{before} {after}"

        speaker = self._infer_speaker(before, after, cast)
        entry_index = _find_cast_index(cast, speaker)
        entry = cast[entry_index] if entry_index >= 0 else None

        if entry is not None and entry.gender in {"M", "F"}:
            gender = entry.gender
        else:
            gender = _infer_gender_from_edge(
                before,
                from_right=True,
                ignore_object_pronouns=speaker != GENERIC_SPEAKER,
            )
            if gender == "U":
                gender = _infer_gender_from_edge(after, from_right=False)

        if entry is not None and entry.ageGroup in {"elder", "youth"}:
            age_group = entry.ageGroup
        else:
            age_group = _infer_age_from_text(before)
            if age_group == "adult":
                age_group = _infer_age_from_text(after)

        emotion, cue_tag = _infer_emotion_from_text(combined)
        if not emotion:
            emotion = style
        vocal_tag = _leading_vocal_tag(span.inner_text) or cue_tag

        return DirectedSpan(
            paragraph_index=span.paragraph_index,
            text=span.text,
            is_dialogue=True,
            open_offset_utf16=span.open_offset_utf16,
            inner_start_utf16=span.inner_start_utf16,
            inner_end_utf16=span.inner_end_utf16,
            close_end_utf16=span.close_end_utf16,
            speaker=speaker,
            gender=gender or "U",
            age_group=age_group or "adult",
            persona=entry.persona if entry is not None else "",
            emotion=emotion,
            vocal_tag=vocal_tag,
            seed=42,
        )

    def _infer_speaker(
        self,
        before_context: str,
        after_context: str,
        cast: Sequence[CastEntry],
    ) -> str:
        for context in (before_context, after_context):
            if not context or not context.strip():
                continue
            matches: list[tuple[int, int, str]] = []
            for entry in cast:
                names = [entry.name, *entry.aliases]
                for name in names:
                    clean = (name or "").strip()
                    if clean and clean in context:
                        matches.append((context.rfind(clean), len(clean), entry.name))
            if matches:
                matches.sort()
                return matches[-1][2]

            verb_matches = list(_SPEECH_VERB_RE.finditer(context))
            for match in reversed(verb_matches):
                clean = sanitize_character_name(match.group(1))
                if clean:
                    return clean
        return GENERIC_SPEAKER

    # -- voice resolution ----------------------------------------------
    def _resolve_narrator(
        self,
        voices: Sequence[_VoiceInfo],
        defaults: Mapping[str, Any],
        narrator_voice_id: str,
        narrator_voice_name: str,
    ) -> _VoiceInfo:
        requested = _as_str(narrator_voice_id)
        if requested:
            voice = _voice_by_id(voices, requested)
            if voice is not None:
                if narrator_voice_name:
                    return _VoiceInfo(
                        voice_id=voice.voice_id,
                        name=narrator_voice_name,
                        gender=voice.gender,
                        age_group=voice.age_group,
                        description=voice.description,
                        voice_type=voice.voice_type,
                        order=voice.order,
                        narrator_like=True,
                    )
                return voice
            if not voices:
                return _VoiceInfo(
                    voice_id=requested,
                    name=narrator_voice_name or requested,
                    gender="U",
                    age_group="adult",
                    narrator_like=True,
                )

        default_id = _lookup_default(
            defaults,
            (
                "narrator",
                "旁白",
                "narratorVoiceId",
                "narrator_voice_id",
                "default",
            ),
        )
        if default_id:
            voice = _voice_by_id(voices, default_id)
            if voice is not None:
                return voice

        for voice in voices:
            if voice.narrator_like:
                return voice
        for voice in voices:
            if voice.gender == "M":
                return voice
        if voices:
            return voices[0]
        return _VoiceInfo(
            voice_id="",
            name="",
            gender="U",
            age_group="adult",
            narrator_like=True,
        )

    def _default_character_voice(
        self,
        defaults: Mapping[str, Any],
        gender: str,
        age_group: str,
    ) -> str:
        keys: list[str] = []
        if age_group == "elder":
            keys.extend(("elder", "长者", "老年", "elderVoiceId", "elder_voice_id"))
        if gender == "F":
            keys.extend(
                (
                    "female",
                    "女",
                    "女声",
                    "F",
                    "femaleVoiceId",
                    "female_voice_id",
                )
            )
        elif gender == "M":
            keys.extend(
                ("male", "男", "男声", "M", "maleVoiceId", "male_voice_id")
            )
        keys.extend(("default", "character", "角色", "人物对白"))
        return _lookup_default(defaults, keys)

    def _resolve_character_voice(
        self,
        entry: CastEntry,
        span: DirectedSpan,
        voices: Sequence[_VoiceInfo],
        defaults: Mapping[str, Any],
        used_counts: Mapping[str, int],
        narrator_id: str,
        *,
        suggested_voice_id: str = "",
    ) -> _VoiceInfo:
        """Resolve one character's voice for the chapter.

        Priority: user lock -> existing binding -> LLM suggestion ->
        heuristic pick -> ``defaultVoices`` as the *final* fallback only.
        """
        gender = (
            entry.gender
            if entry.gender in {"M", "F"}
            else (span.gender if span.gender in {"M", "F"} else "U")
        )
        age_group = entry.ageGroup or span.age_group or "adult"

        if entry.lockedByUser:
            locked = _voice_by_id(voices, entry.voice_id)
            if locked is not None:
                return locked
            if not voices and entry.voice_id:
                return _VoiceInfo(
                    voice_id=entry.voice_id,
                    name=entry.voiceName or entry.voice_id,
                    gender=gender,
                    age_group=age_group,
                    voice_type="locked",
                )

        if entry.voice_id:
            existing = _voice_by_id(voices, entry.voice_id)
            if (
                existing is not None
                and existing.voice_id != narrator_id
                and _gender_compatible(existing.gender, gender, allow_unknown=False)
            ):
                return existing

        for suggestion in (_as_str(suggested_voice_id), _as_str(span.voice_id)):
            if not suggestion:
                continue
            voice = _voice_by_id(voices, suggestion)
            if (
                voice is not None
                and voice.voice_id != narrator_id
                and _gender_compatible(voice.gender, gender, allow_unknown=False)
            ):
                return voice

        picked = self._pick_voice(
            voices,
            gender=gender,
            age_group=age_group,
            persona=entry.persona or span.persona,
            used_counts=used_counts,
            narrator_id=narrator_id,
        )
        if picked.voice_id:
            return picked

        default_id = self._default_character_voice(defaults, gender, age_group)
        if default_id:
            voice = _voice_by_id(voices, default_id)
            if voice is not None and _gender_compatible(
                voice.gender, gender, allow_unknown=False
            ):
                return voice
            if not voices:
                return _VoiceInfo(
                    voice_id=default_id,
                    name=default_id,
                    gender=gender,
                    age_group=age_group,
                )
        return picked

    def _pick_voice(
        self,
        voices: Sequence[_VoiceInfo],
        *,
        gender: str,
        age_group: str,
        persona: str,
        used_counts: Mapping[str, int],
        narrator_id: str,
    ) -> _VoiceInfo:
        if not voices:
            return _VoiceInfo(voice_id="", name="", gender=gender, age_group=age_group)

        pool = [voice for voice in voices if voice.voice_id != narrator_id]
        if not pool:
            pool = list(voices)

        if gender in {"M", "F"}:
            strict = [voice for voice in pool if voice.gender == gender]
            if not strict:
                strict = [voice for voice in voices if voice.gender == gender]
            if strict:
                pool = strict
            else:
                neutral = [voice for voice in pool if voice.gender == "U"]
                if not neutral:
                    neutral = [voice for voice in voices if voice.gender == "U"]
                if neutral:
                    pool = neutral
        else:
            neutral = [voice for voice in pool if voice.gender == "U"]
            if neutral:
                pool = neutral

        if age_group == "elder":
            elder = [voice for voice in pool if voice.age_group == "elder"]
            if elder:
                pool = elder

        allow_dialect = "方言" in persona or "口音" in persona

        def score(voice: _VoiceInfo) -> int:
            value = 0
            if voice.voice_type and voice.voice_type != "default":
                value += 10
            if age_group == "elder":
                value += 25 if voice.age_group == "elder" else -10
            elif age_group == "youth":
                if voice.age_group == "youth":
                    value += 15
                if voice.age_group == "elder":
                    value -= 25
            else:
                if voice.age_group == "elder":
                    value -= 20
                if "奶气" in voice.description or "猫娘" in voice.description:
                    value -= 18
            if not allow_dialect and _is_regional_dialect(
                voice.name, voice.description
            ):
                value -= 5
            if persona:
                voice_text = f"{voice.name} {voice.description}"
                for group in _PERSONA_TRAITS:
                    if any(trait in persona for trait in group) and any(
                        trait in voice_text for trait in group
                    ):
                        value += 18
            value -= used_counts.get(voice.voice_id, 0) * 25
            return value

        return max(pool, key=score)

    def _route_generic_voice(
        self,
        voices: Sequence[_VoiceInfo],
        defaults: Mapping[str, Any],
        gender: str,
        age_group: str,
        used_counts: Mapping[str, int],
        narrator_id: str,
    ) -> _VoiceInfo:
        default_id = self._default_character_voice(defaults, gender, age_group)
        if default_id:
            voice = _voice_by_id(voices, default_id)
            if voice is not None and _gender_compatible(
                voice.gender, gender, allow_unknown=False
            ):
                return voice
        return self._pick_voice(
            voices,
            gender=gender,
            age_group=age_group,
            persona="",
            used_counts=used_counts,
            narrator_id=narrator_id,
        )

    def _resolve_all(
        self,
        spans: Sequence[DirectedSpan],
        cast: list[CastEntry],
        voices: Sequence[_VoiceInfo],
        defaults: Mapping[str, Any],
        *,
        chapter_index: int,
        narrator_voice_id: str,
        narrator_voice_name: str,
        known_characters: Sequence[str] | None,
    ) -> None:
        narrator = self._resolve_narrator(
            voices, defaults, narrator_voice_id, narrator_voice_name
        )
        used_counts: dict[str, int] = {}
        for entry in cast:
            if entry.voice_id:
                used_counts[entry.voice_id] = used_counts.get(entry.voice_id, 0) + 1

        if known_characters:
            for raw_name in known_characters:
                clean = sanitize_character_name(raw_name)
                if clean is None:
                    continue
                if _find_cast_index(cast, clean) < 0:
                    cast.append(
                        CastEntry(
                            name=clean,
                            lineCount=0,
                            lastSeenChapterIndex=chapter_index,
                        )
                    )

        # A lock pointing at an upstream-invalid voice id (for example one
        # imported from a stale cloud catalogue) is downgraded instead of
        # being propagated or raising.
        for entry in cast:
            if not entry.lockedByUser or not voices:
                continue
            if _voice_by_id(voices, entry.voice_id) is not None:
                continue
            entry.lockedByUser = False
            entry.voice_id = ""
            entry.voiceName = ""
            fallback = self._pick_voice(
                voices,
                gender=entry.gender if entry.gender in {"M", "F"} else "U",
                age_group=entry.ageGroup or "adult",
                persona=entry.persona,
                used_counts=used_counts,
                narrator_id=narrator.voice_id,
            )
            if fallback.voice_id:
                entry.voice_id = fallback.voice_id
                entry.voiceName = fallback.name
                used_counts[fallback.voice_id] = (
                    used_counts.get(fallback.voice_id, 0) + 1
                )

        # ---- Pass 1: aggregate each character's lines and vote the chapter
        # consensus (gender / age / persona / suggested voice).
        grouped: dict[str, list[tuple[int, DirectedSpan]]] = {}
        for index, span in enumerate(spans):
            if not span.is_dialogue:
                continue
            speaker = (span.speaker or "").strip()
            if not speaker or speaker in {GENERIC_SPEAKER, "未知"}:
                continue
            known_index = _find_cast_index(cast, speaker)
            key = cast[known_index].name if known_index >= 0 else speaker
            grouped.setdefault(key, []).append((index, span))

        # ---- Pass 2: resolve exactly one voice per character for the whole
        # chapter, then backfill every span with that single binding.
        resolved: dict[int, tuple[CastEntry, _VoiceInfo]] = {}
        for key, members in grouped.items():
            chapter_gender, gender_votes = _vote_chapter_gender(
                members, self._llm_dialogue_indices
            )
            chapter_age = _vote_chapter_age(members, self._llm_dialogue_indices)
            chapter_persona = _vote_chapter_persona(members)
            suggested_voice_id = _vote_suggested_voice(
                members, voices, narrator.voice_id
            )

            entry_index = _find_cast_index(cast, key)
            if entry_index < 0:
                cast.append(
                    CastEntry(
                        name=key,
                        gender=chapter_gender
                        if chapter_gender in {"M", "F"}
                        else "U",
                        ageGroup=chapter_age or "adult",
                        persona=chapter_persona,
                        lineCount=0,
                        lastSeenChapterIndex=chapter_index,
                    )
                )
                entry_index = len(cast) - 1
            entry = cast[entry_index]
            original_line_count = entry.lineCount

            if entry.gender not in {"M", "F"} and chapter_gender in {"M", "F"}:
                entry.gender = chapter_gender
            if (
                not entry.lockedByUser
                and original_line_count <= 2
                and chapter_gender in {"M", "F"}
                and entry.gender in {"M", "F"}
                and entry.gender != chapter_gender
                and gender_votes.get(chapter_gender, 0) >= 2
            ):
                # Low-confidence entry contradicted by the whole chapter:
                # flip the gender and drop the mismatched voice so the
                # character can be recast below.
                entry.gender = chapter_gender
                previous_voice_id = entry.voice_id
                entry.voice_id = ""
                entry.voiceName = ""
                if previous_voice_id:
                    remaining = used_counts.get(previous_voice_id, 0) - 1
                    if remaining > 0:
                        used_counts[previous_voice_id] = remaining
                    else:
                        used_counts.pop(previous_voice_id, None)

            if chapter_age:
                entry.ageGroup = chapter_age
            if chapter_persona:
                entry.persona = chapter_persona
            entry.lineCount += len(members)
            entry.lastSeenChapterIndex = max(
                entry.lastSeenChapterIndex, chapter_index
            )

            voice = self._resolve_character_voice(
                entry,
                members[0][1],
                voices,
                defaults,
                used_counts,
                narrator.voice_id,
                suggested_voice_id=suggested_voice_id,
            )
            if not entry.lockedByUser:
                previous_voice_id = entry.voice_id
                if previous_voice_id != voice.voice_id:
                    if previous_voice_id:
                        remaining = used_counts.get(previous_voice_id, 0) - 1
                        if remaining > 0:
                            used_counts[previous_voice_id] = remaining
                        else:
                            used_counts.pop(previous_voice_id, None)
                    entry.voice_id = voice.voice_id
                    entry.voiceName = voice.name if voice.voice_id else ""
                    if voice.voice_id:
                        used_counts[voice.voice_id] = (
                            used_counts.get(voice.voice_id, 0) + 1
                        )
                elif not entry.voiceName:
                    entry.voiceName = voice.name
            resolved[entry_index] = (entry, voice)

        for span in spans:
            if not span.is_dialogue:
                span.speaker = NARRATOR
                span.voice_id = narrator.voice_id
                span.voice_name = narrator.name
                continue

            speaker = (span.speaker or "").strip()
            if not speaker or speaker in {GENERIC_SPEAKER, "未知"}:
                voice = self._route_generic_voice(
                    voices,
                    defaults,
                    span.gender or "U",
                    span.age_group or "adult",
                    used_counts,
                    narrator.voice_id,
                )
                span.speaker = GENERIC_SPEAKER
                span.voice_id = voice.voice_id
                span.voice_name = voice.name
                used_counts[voice.voice_id] = used_counts.get(voice.voice_id, 0) + 1
                continue

            item = resolved.get(_find_cast_index(cast, speaker))
            if item is None:  # pragma: no cover - defensive
                voice = self._route_generic_voice(
                    voices,
                    defaults,
                    span.gender or "U",
                    span.age_group or "adult",
                    used_counts,
                    narrator.voice_id,
                )
                span.speaker = GENERIC_SPEAKER
                span.voice_id = voice.voice_id
                span.voice_name = voice.name
                continue

            entry, voice = item
            span.speaker = entry.name
            span.gender = entry.gender if entry.gender in {"M", "F"} else span.gender
            span.age_group = entry.ageGroup or span.age_group
            span.persona = entry.persona or span.persona
            span.voice_id = voice.voice_id
            span.voice_name = voice.name

    # -- optional LLM pass ---------------------------------------------
    def _llm_configured(self) -> bool:
        config = self.config
        return bool(
            _as_str(getattr(config, "llm_base_url", ""))
            and _as_str(getattr(config, "llm_api_key", ""))
            and _as_str(getattr(config, "llm_model", ""))
        )

    async def _refine_with_llm(
        self,
        spans: Sequence[DirectedSpan],
        cast: Sequence[CastEntry],
        voices: Sequence[_VoiceInfo],
        *,
        prev_tail_paragraphs: Sequence[str] | None = None,
        chapter_index: int = 0,
        body_text: str = "",
        narrator_voice_id: str = "",
        narrator_voice_name: str = "",
        defaults: Mapping[str, Any] | None = None,
    ) -> None:
        self._llm_success_windows = 0
        self._llm_total_windows = 0
        windows = self._build_llm_windows(spans)
        if not windows:
            return
        narrator = self._resolve_narrator(
            voices,
            defaults or {},
            narrator_voice_id,
            narrator_voice_name,
        )
        known_characters = [
            _format_known_character(entry)
            for entry in _select_active_cast(cast, chapter_index, body_text)
        ]
        roster = self._build_casting_roster(
            voices, narrator_id=narrator.voice_id, cast=cast
        )
        context_block = self._build_prev_context_block(prev_tail_paragraphs)
        window_texts: list[str] = []
        for window_index, (lines, _indices) in enumerate(windows):
            text = "\n".join(lines)
            if context_block and window_index == 0:
                text = f"{context_block}\n{text}"
            window_texts.append(text)
        self._llm_total_windows = len(window_texts)
        timeout_sec = float(getattr(self.config, "llm_timeout_sec", 75.0) or 75.0)
        if self._http_client is None:
            async with httpx.AsyncClient(
                trust_env=False, timeout=timeout_sec
            ) as batch_client:
                self._batch_http_client = batch_client
                try:
                    results = await asyncio.gather(
                        *(
                            self._call_llm(w_text, known_characters, roster)
                            for w_text in window_texts
                        ),
                        return_exceptions=True,
                    )
                finally:
                    self._batch_http_client = None
        else:
            results = await asyncio.gather(
                *(
                    self._call_llm(w_text, known_characters, roster)
                    for w_text in window_texts
                ),
                return_exceptions=True,
            )
        attributions: dict[int, dict[str, Any]] = {}
        for (_lines, window_indices), result in zip(windows, results):
            if isinstance(result, BaseException):
                logger.warning(
                    "LLM director window failed for chapter %s: %s",
                    chapter_index,
                    result,
                )
                continue
            self._llm_success_windows += 1
            allowed_indices = set(window_indices)
            for item in result:
                if not isinstance(item, Mapping):
                    continue
                quote_index = _coerce_int(
                    item.get("q")
                    if item.get("q") is not None
                    else item.get("n", item.get("index", item.get("quote")))
                )
                if (
                    quote_index is None
                    or quote_index not in allowed_indices
                    or not (0 <= quote_index < len(spans))
                ):
                    continue
                attributions[quote_index] = dict(item)
        self._llm_dialogue_indices = {
            index
            for index in attributions
            if 0 <= index < len(spans) and spans[index].is_dialogue
        }
        self._apply_llm_attributions(spans, attributions)

    @staticmethod
    def _build_prev_context_block(
        paragraphs: Sequence[str] | None,
    ) -> str:
        """Render the read-only previous-chapter tail for the first window."""
        if not paragraphs:
            return ""
        cleaned = [
            str(paragraph).strip()
            for paragraph in paragraphs
            if paragraph is not None and str(paragraph).strip()
        ]
        if not cleaned:
            return ""
        tail = cleaned[-3:]
        return "【前章末尾上下文（只读，请勿为以下行输出编号）】\n" + "\n".join(
            tail
        )

    def _build_llm_windows(
        self, spans: Sequence[DirectedSpan], max_chars: int = 3500, overlap: int = 500
    ) -> list[tuple[list[str], list[int]]]:
        windows: list[tuple[list[str], list[int]]] = []
        body_lines: list[str] = []
        body_indices: list[int] = []
        prefix_lines: list[str] = []
        total = 0

        def overlap_prefix(lines: Sequence[str]) -> list[str]:
            """Turn the previous window tail into read-only context."""
            kept: list[str] = []
            kept_total = 0
            for previous_line in reversed(lines):
                if kept_total + len(previous_line) + 1 > overlap:
                    break
                kept.insert(0, re.sub(r"^\[[QN]\d+\]\s*", "", previous_line))
                kept_total += len(previous_line) + 1
            if not kept:
                return []
            return [
                "【上文衔接（只读，请勿为以下行输出编号）】",
                *kept,
            ]

        for index, span in enumerate(spans):
            text = (span.text or "").strip()
            if not text:
                continue
            if span.is_dialogue:
                line = f"[Q{index}] {text}"
            else:
                line = f"[N{index}] {text}"
            if body_lines and total + len(line) + 1 > max_chars:
                windows.append((prefix_lines + body_lines, body_indices))
                prefix_lines = overlap_prefix(body_lines)
                body_lines = []
                body_indices = []
                total = 0
            body_lines.append(line)
            body_indices.append(index)
            total += len(line) + 1
        if body_lines:
            windows.append((prefix_lines + body_lines, body_indices))
        return windows

    def _build_casting_roster(
        self,
        voices: Sequence[_VoiceInfo],
        *,
        narrator_id: str = "",
        cast: Sequence[CastEntry] = (),
    ) -> str:
        if not voices:
            return ""
        pool = [voice for voice in voices if voice.voice_id != narrator_id]
        if not pool:
            pool = list(voices)

        used_by_voice: dict[str, list[str]] = {}
        for entry in cast:
            voice_id = _as_str(_attr(entry, "voice_id", "voiceId"))
            name = _as_str(_attr(entry, "name"))
            if not voice_id or not name:
                continue
            names = used_by_voice.setdefault(voice_id, [])
            if name not in names:
                names.append(name)

        candidates = [
            voice
            for voice in pool
            if _as_str(voice.voice_type, "personal").strip().lower() != "default"
            and not _is_regional_dialect(voice.name, voice.description)
        ]

        def pick(gender: str) -> list[_VoiceInfo]:
            group = [voice for voice in candidates if voice.gender == gender]
            elders = [voice for voice in group if voice.age_group == "elder"][:2]
            others = [voice for voice in group if voice.age_group != "elder"]
            return (elders + others)[:10]

        selected = pick("M") + pick("F") + [
            voice for voice in candidates if voice.gender == "U"
        ][:2]
        seen: set[str] = set()
        lines: list[str] = []
        for voice in selected:
            if voice.voice_id in seen:
                continue
            seen.add(voice.voice_id)
            gender = {"M": "男", "F": "女"}.get(voice.gender, "中性")
            description = (voice.description or "").replace("\n", " ")[:48]
            line = (
                f"- {voice.voice_id} | {gender} | {voice.age_group} | "
                f"{voice.name}：{description}"
            )
            used_names = used_by_voice.get(voice.voice_id)
            if used_names:
                line += f" [已用: {'、'.join(used_names)}]"
            lines.append(line)
        return "\n".join(lines)

    async def _call_llm(
        self,
        text: str,
        known_characters: Sequence[str],
        roster: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> list[Any]:
        config = self.config
        base_url = _as_str(config.llm_base_url).rstrip("/")
        url = f"{base_url}/chat/completions"

        system_prompt = (
            "你是有声书剧本导演与选角总监。\n"
            "[Q编号] 是角色对白：必须为正文窗内每条 [Q编号] 输出归属对象，"
            "q 严格对应 [Q编号] 原整数，禁止从 0 重编。\n"
            "[N编号] 是旁白，默认无需输出；仅在极少数需要明显语气转折或停顿时，"
            "才可选输出 "
            '{"n":编号,"emotion":"...","vocal":"...","pauseAfterMs":400}，'
            "且严禁修改旁白的 speaker 与 voice_id。\n"
            "若用户文本开头存在【上文衔接（只读，请勿为以下行输出编号）】或"
            "【前章末尾上下文（只读，请勿为以下行输出编号）】，这些内容仅作指代参考，"
            "禁止为只读区内容输出任何条目。\n"
            "为对白判断：speaker(角色名)、gender(严格 M/F/U)、"
            "age(youth/adult/elder)、"
            "persona(6字内人设声线)、voice_id(从候选音色库中严格按性别选最贴合人设的"
            "voice_id)、emotion(10字内语气指令)、"
            "vocal(仅限 \"\" / \"笑\" / \"叹气\" / \"咳嗽\" / \"清嗓子\")、"
            "pauseAfterMs(可选，80-1200 整数毫秒)。\n"
            "新角色优先从候选音色库中未标注 [已用: ...] 的同性别音色中选择，"
            "严禁男选女或女选男；已知角色优先复用原名和已绑定的 voice_id。\n"
        )
        if known_characters:
            system_prompt += "本书已知角色（优先复用原名和已绑定的 voice_id）：" + "、".join(
                known_characters
            ) + "\n"
        if roster:
            system_prompt += "候选音色库：\n" + roster + "\n"
        system_prompt += (
            "严格输出 JSON 数组，不要输出任何额外解释：\n"
            '[{"q":0,"speaker":"林凡","gender":"M","age":"youth",'
            '"persona":"沉稳青年男","voice_id":"voc_xxx","emotion":"冷淡试探",'
            '"vocal":"笑"}]'
        )

        payload = {
            "model": _as_str(config.llm_model),
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": text},
            ],
        }
        headers = {
            "Authorization": f"Bearer {_as_str(config.llm_api_key)}",
            "Content-Type": "application/json",
        }

        max_retries = max(int(getattr(config, "llm_max_retries", 1) or 0), 0)
        timeout_sec = float(getattr(config, "llm_timeout_sec", 75.0) or 75.0)
        client = client or self._http_client or getattr(
            self, "_batch_http_client", None
        )
        attempt = 0
        while True:
            try:
                if client is not None:
                    response = await client.post(url, json=payload, headers=headers)
                else:
                    async with httpx.AsyncClient(
                        trust_env=False, timeout=timeout_sec
                    ) as temp_client:
                        response = await temp_client.post(
                            url, json=payload, headers=headers
                        )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= max_retries:
                    raise
                attempt += 1
                logger.warning(
                    "LLM request failed (%s); retrying %s/%s",
                    exc,
                    attempt,
                    max_retries,
                )
                await asyncio.sleep(1.5)
                continue
            parsed = self._parse_llm_response(response)
            if not self._llm_response_retryable(response, parsed):
                return parsed
            if attempt >= max_retries:
                return parsed
            attempt += 1
            logger.warning(
                "LLM response unusable (status=%s); retrying %s/%s",
                getattr(response, "status_code", "?"),
                attempt,
                max_retries,
            )
            await asyncio.sleep(1.5)

    @staticmethod
    def _extract_llm_content(response: Any) -> str | None:
        try:
            data = response.json()
        except Exception:
            return None
        if not isinstance(data, Mapping):
            return None
        content: Any = ""
        choices = data.get("choices")
        if isinstance(choices, Sequence) and choices:
            first = choices[0]
            if isinstance(first, Mapping):
                message = first.get("message")
                if isinstance(message, Mapping):
                    content = message.get("content") or ""
                if not content:
                    content = first.get("text") or ""
        if not content:
            content = data.get("content") or data.get("response") or ""
        if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
            parts: list[str] = []
            for part in content:
                if isinstance(part, Mapping):
                    parts.append(str(part.get("text") or ""))
                elif isinstance(part, str):
                    parts.append(part)
            content = "".join(parts)
        return str(content)

    def _parse_llm_response(self, response: Any) -> list[Any]:
        try:
            status = int(getattr(response, "status_code", 200) or 200)
        except (TypeError, ValueError):
            status = 200
        if status >= 400:
            return []
        content = self._extract_llm_content(response)
        if content is None:
            return []
        return _parse_attributions_json(content)

    def _llm_response_retryable(self, response: Any, parsed: Sequence[Any]) -> bool:
        """Whether an empty LLM result is worth retrying."""
        try:
            status = int(getattr(response, "status_code", 200) or 200)
        except (TypeError, ValueError):
            status = 200
        if status >= 500:
            return True
        if status >= 400 or parsed:
            return False
        content = self._extract_llm_content(response)
        if content is None:
            try:
                body = str(response.text)
            except Exception:
                body = ""
            return bool(body.strip())
        if not content.strip():
            return False
        return not _parse_attributions_payload(content)[1]

    def _apply_llm_attributions(
        self,
        spans: Sequence[DirectedSpan],
        attributions: Mapping[int, Mapping[str, Any]],
    ) -> None:
        for quote_index, raw in attributions.items():
            if not (0 <= quote_index < len(spans)):
                continue
            span = spans[quote_index]
            emotion = _as_str(raw.get("emotion", raw.get("emotionInstruction")))
            if emotion:
                span.emotion = emotion
            vocal_tag = sanitize_vocal_tag(
                _as_str(
                    raw.get("vocal", raw.get("vocalTag", raw.get("vocal_tag")))
                )
            )
            if vocal_tag:
                span.vocal_tag = vocal_tag
            pause_after_ms = _coerce_pause_ms(
                raw.get("pauseAfterMs", raw.get("pause_after_ms"))
            )
            if pause_after_ms is not None:
                span.pause_after_ms = pause_after_ms
            # Narration keeps the narrator voice: the LLM may only shape its
            # delivery, never its speaker or voice id.
            if not span.is_dialogue:
                continue
            speaker = sanitize_character_name(
                raw.get("speaker", raw.get("name", raw.get("character")))
            )
            if speaker:
                span.speaker = speaker
            gender = _normalize_gender(raw.get("gender", raw.get("genderHint")))
            if gender in {"M", "F"}:
                span.gender = gender
            age_group = _normalize_age(
                raw.get("age", raw.get("ageGroup", raw.get("age_group")))
            )
            if age_group:
                span.age_group = age_group
            persona = _as_str(raw.get("persona"))
            if persona:
                span.persona = persona
            suggested_voice = _as_str(
                raw.get(
                    "voice_id",
                    raw.get("voiceId", raw.get("voice", "")),
                )
            )
            if suggested_voice:
                span.voice_id = suggested_voice


def _coerce_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_attributions_json(raw_content: str) -> list[Any]:
    """Parse an LLM JSON array, returning ``[]`` when it cannot be parsed."""
    return _parse_attributions_payload(raw_content)[0]


def _recover_attribution_objects(text: str) -> list[Any]:
    """Salvage complete JSON objects from a truncated array."""
    decoder = json.JSONDecoder()
    recovered: list[Any] = []
    position = 0
    length = len(text)
    while position < length:
        if text[position] != "{":
            position += 1
            continue
        try:
            obj, end = decoder.raw_decode(text, position)
        except (TypeError, ValueError):
            position += 1
            continue
        if isinstance(obj, Mapping):
            recovered.append(obj)
        position = max(end, position + 1)
    return recovered


def _parse_attributions_payload(raw_content: str) -> tuple[list[Any], bool]:
    """Parse an LLM JSON array and report whether the content was usable."""
    if not raw_content or not raw_content.strip():
        return [], True
    cleaned = raw_content.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.removeprefix("```json").removeprefix("```")
        cleaned = cleaned.removeprefix("```")
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
        cleaned = cleaned.strip()
    start = cleaned.find("[")
    if start < 0:
        return [], False
    end = cleaned.rfind("]")
    if end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
        except (TypeError, ValueError):
            pass
        else:
            if isinstance(parsed, Mapping):
                for key in ("attributions", "quotes", "characters", "data"):
                    value = parsed.get(key)
                    if isinstance(value, list):
                        return value, True
                return [], True
            if isinstance(parsed, list):
                return parsed, True
            return [], False
    recovered = _recover_attribution_objects(cleaned[start:])
    if recovered:
        return recovered, True
    return [], False


__all__ = ["ChapterDirector", "GENERIC_SPEAKER", "NARRATOR", "sanitize_character_name"]
