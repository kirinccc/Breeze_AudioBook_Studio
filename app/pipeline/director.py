"""Chapter director: rule-based casting with an optional LLM refinement pass."""

from __future__ import annotations

import json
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

NARRATOR = "旁白"
GENERIC_SPEAKER = "人物对白"

_OPENING_QUOTES = frozenset("“「『")
_CLOSING_QUOTES = frozenset("”」』")
_NARRATOR_MODES = {"single_narrator", "single", "narrator", "story"}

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
    r"(?:说道|笑道|怒道|叹道|喝道|问道|答道|低声道|沉声道|冷笑道|嗤笑道|淡淡道|"
    r"轻声道|朗声道|高声道|开口道|喊道|叫道|叹了口气|冷笑一声|嗤笑一声|微微一笑|"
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
            "娘",
            "姐儿",
            "姐",
            "female",
            "woman",
            "girl",
            "lady",
        )
    )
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
            "male",
            "man",
            "boy",
            "gentleman",
        )
    )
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


def _infer_gender_from_text(text: str) -> str:
    if not text:
        return "U"
    best_position = -1
    best_gender = "U"
    for cue in _FEMALE_CUES:
        position = text.rfind(cue)
        if position > best_position:
            best_position = position
            best_gender = "F"
    for cue in _MALE_CUES:
        position = text.rfind(cue)
        if position > best_position:
            best_position = position
            best_gender = "M"
    return best_gender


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


def _gender_compatible(voice_gender: str, desired: str) -> bool:
    if desired not in {"M", "F"}:
        return True
    if voice_gender in {desired, "U"}:
        return True
    return False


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
                )
            except Exception:  # pragma: no cover - never let the LLM break a job
                pass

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
            gender = _infer_gender_from_text(before)
            if gender == "U":
                gender = _infer_gender_from_text(after)
            if gender == "U":
                gender = _infer_gender_from_text(combined)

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
    ) -> _VoiceInfo:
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
            if existing is not None and _gender_compatible(existing.gender, gender):
                return existing
            if not voices:
                return _VoiceInfo(
                    voice_id=entry.voice_id,
                    name=entry.voiceName or entry.voice_id,
                    gender=gender,
                    age_group=age_group,
                )

        suggested = _as_str(span.voice_id)
        if suggested:
            voice = _voice_by_id(voices, suggested)
            if voice is not None and _gender_compatible(voice.gender, gender):
                return voice

        default_id = self._default_character_voice(defaults, gender, age_group)
        if default_id:
            voice = _voice_by_id(voices, default_id)
            if voice is not None and _gender_compatible(voice.gender, gender):
                return voice

        return self._pick_voice(
            voices,
            gender=gender,
            age_group=age_group,
            persona=entry.persona or span.persona,
            used_counts=used_counts,
            narrator_id=narrator_id,
        )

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
        elif age_group == "youth":
            youth = [voice for voice in pool if voice.age_group == "youth"]
            if youth:
                pool = youth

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
            value -= used_counts.get(voice.voice_id, 0) * 12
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
            if voice is not None and _gender_compatible(voice.gender, gender):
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

            entry_index = _find_cast_index(cast, speaker)
            if entry_index < 0:
                cast.append(
                    CastEntry(
                        name=speaker,
                        gender=span.gender or "U",
                        ageGroup=span.age_group or "adult",
                        persona=span.persona,
                        lineCount=0,
                        lastSeenChapterIndex=chapter_index,
                    )
                )
                entry_index = len(cast) - 1

            entry = cast[entry_index]
            if entry.gender not in {"M", "F"} and span.gender in {"M", "F"}:
                entry.gender = span.gender
            if entry.ageGroup in {"", "U", "adult"} and span.age_group in {
                "elder",
                "youth",
            }:
                entry.ageGroup = span.age_group
            if not entry.persona and span.persona:
                entry.persona = span.persona
            entry.lineCount += 1
            entry.lastSeenChapterIndex = max(
                entry.lastSeenChapterIndex, chapter_index
            )

            voice = self._resolve_character_voice(
                entry,
                span,
                voices,
                defaults,
                used_counts,
                narrator.voice_id,
            )
            if not entry.lockedByUser:
                if entry.voice_id != voice.voice_id:
                    entry.voice_id = voice.voice_id
                    entry.voiceName = voice.name
                elif not entry.voiceName:
                    entry.voiceName = voice.name
            span.speaker = entry.name
            span.gender = entry.gender if entry.gender in {"M", "F"} else span.gender
            span.age_group = entry.ageGroup or span.age_group
            span.persona = entry.persona or span.persona
            span.voice_id = voice.voice_id
            span.voice_name = voice.name
            used_counts[voice.voice_id] = used_counts.get(voice.voice_id, 0) + 1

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
    ) -> None:
        windows = self._build_llm_windows(spans)
        if not windows:
            return
        known_characters = [
            f"{entry.name}({entry.gender}/{entry.ageGroup})"
            for entry in _select_active_cast(cast, chapter_index, body_text)
        ]
        roster = self._build_casting_roster(voices)
        context_block = self._build_prev_context_block(prev_tail_paragraphs)
        attributions: dict[int, dict[str, Any]] = {}
        for window_index, (lines, _indices) in enumerate(windows):
            text = "\n".join(lines)
            if context_block and window_index == 0:
                text = f"{context_block}\n{text}"
            result = await self._call_llm(text, known_characters, roster)
            for item in result:
                if not isinstance(item, Mapping):
                    continue
                quote_index = _coerce_int(
                    item.get("q")
                    if item.get("q") is not None
                    else item.get("n", item.get("index", item.get("quote")))
                )
                if quote_index is None or not (0 <= quote_index < len(spans)):
                    continue
                attributions[quote_index] = dict(item)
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
        lines: list[str] = []
        indices: list[int] = []
        total = 0
        for index, span in enumerate(spans):
            text = (span.text or "").strip()
            if not text:
                continue
            if span.is_dialogue:
                line = f"[Q{index}] {text}"
            else:
                line = f"[N{index}] {text}"
            if lines and total + len(line) + 1 > max_chars:
                windows.append((list(lines), list(indices)))
                keep_lines: list[str] = []
                keep_indices: list[int] = []
                keep_total = 0
                for previous_line, previous_index in zip(
                    reversed(lines), reversed(indices)
                ):
                    if keep_total + len(previous_line) + 1 > overlap:
                        break
                    keep_lines.insert(0, previous_line)
                    keep_indices.insert(0, previous_index)
                    keep_total += len(previous_line) + 1
                lines = keep_lines
                indices = keep_indices
                total = keep_total
            lines.append(line)
            indices.append(index)
            total += len(line) + 1
        if lines:
            windows.append((lines, indices))
        return windows

    def _build_casting_roster(self, voices: Sequence[_VoiceInfo]) -> str:
        if not voices:
            return ""
        lines: list[str] = []
        for voice in voices[:24]:
            gender = {"M": "男", "F": "女"}.get(voice.gender, "中性")
            description = (voice.description or "").replace("\n", " ")[:48]
            lines.append(
                f"- {voice.voice_id} | {gender} | {voice.age_group} | "
                f"{voice.name}：{description}"
            )
        return "\n".join(lines)

    async def _call_llm(
        self,
        text: str,
        known_characters: Sequence[str],
        roster: str,
    ) -> list[Any]:
        config = self.config
        base_url = _as_str(config.llm_base_url).rstrip("/")
        url = f"{base_url}/chat/completions"

        system_prompt = (
            "你是有声书剧本导演与选角总监。文本中带 [Q编号] 的是角色对白，"
            "带 [N编号] 的是旁白。请为每行判断："
            "speaker(角色名)、gender(严格 M/F/U)、age(youth/adult/elder)、"
            "persona(6字内人设声线)、voice_id(从候选音色库中严格按性别选最贴合人设的"
            "voice_id，严禁男选女或女选男)、emotion(10字内语气指令)、"
            "vocal(仅限 \"\" / \"笑\" / \"叹气\" / \"咳嗽\" / \"清嗓子\")、"
            "pauseAfterMs(可选，80-1200 整数毫秒)。\n"
            "旁白行 [N编号] 只允许输出 emotion、vocal、pauseAfterMs，"
            "严禁修改旁白的 speaker 与 voice_id。\n"
        )
        if known_characters:
            system_prompt += "本书已知角色（优先复用原名）：" + "、".join(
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

        if self._http_client is not None:
            response = await self._http_client.post(url, json=payload, headers=headers)
            return self._parse_llm_response(response)

        async with httpx.AsyncClient(trust_env=False, timeout=15.0) as client:
            response = await client.post(url, json=payload, headers=headers)
            return self._parse_llm_response(response)

    def _parse_llm_response(self, response: Any) -> list[Any]:
        try:
            status = int(getattr(response, "status_code", 200) or 200)
        except (TypeError, ValueError):
            status = 200
        if status >= 400:
            return []
        try:
            data = response.json()
        except Exception:
            return []
        if not isinstance(data, Mapping):
            return []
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
        return _parse_attributions_json(str(content))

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
    if not raw_content:
        return []
    cleaned = raw_content.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.removeprefix("```json").removeprefix("```")
        cleaned = cleaned.removeprefix("```")
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
        cleaned = cleaned.strip()
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except (TypeError, ValueError):
        return []
    if isinstance(parsed, Mapping):
        for key in ("attributions", "quotes", "characters", "data"):
            value = parsed.get(key)
            if isinstance(value, list):
                return value
        return []
    return parsed if isinstance(parsed, list) else []


__all__ = ["ChapterDirector", "GENERIC_SPEAKER", "NARRATOR", "sanitize_character_name"]
