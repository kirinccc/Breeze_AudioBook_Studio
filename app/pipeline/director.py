"""Chapter director: rule-based casting with an optional LLM refinement pass."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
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

# Controlled chapter genres.  Stage A may report one of these directly or use
# one of the style-preset shorthands below.
_CONTROLLED_GENRES: tuple[str, ...] = (
    "古风",
    "都市",
    "悬疑",
    "轻小说",
    "科幻",
    "历史",
    "通用",
)
_STYLE_PRESET_TO_GENRE: dict[str, str] = {
    "xianxia": "古风",
    "wuxia": "古风",
    "xuanhuan": "古风",
    "urban": "都市",
    "modern": "都市",
    "suspense": "悬疑",
    "mystery": "悬疑",
    "light_novel": "轻小说",
    "lightnovel": "轻小说",
    "scifi": "科幻",
    "science_fiction": "科幻",
    "history": "历史",
    "default": "通用",
}
_GENRE_ALIASES: dict[str, str] = {
    "古代": "古风",
    "古装": "古风",
    "仙侠": "古风",
    "修仙": "古风",
    "武侠": "古风",
    "玄幻": "古风",
    "现代": "都市",
    "言情": "都市",
    "推理": "悬疑",
    "惊悚": "悬疑",
    "恐怖": "悬疑",
    "二次元": "轻小说",
    "未来": "科幻",
    "末世": "科幻",
    "穿越": "历史",
    "其他": "通用",
}


def _normalize_genre(raw: Any, style_preset: Any = "") -> str:
    """Normalize a chapter genre claim into the controlled vocabulary.

    An explicit, recognizable chapter genre wins; otherwise the chapter style
    preset supplies the fallback.  Unknown inputs collapse to ``"通用"``.
    """
    text = _as_str(raw).strip()
    if text:
        if text in _CONTROLLED_GENRES:
            return text
        lowered = text.lower().replace("-", "_").replace(" ", "_")
        if lowered in _STYLE_PRESET_TO_GENRE:
            return _STYLE_PRESET_TO_GENRE[lowered]
        if text in _GENRE_ALIASES:
            return _GENRE_ALIASES[text]
        for alias, genre in _GENRE_ALIASES.items():
            if alias in text:
                return genre
    style = _as_str(style_preset).strip().lower().replace("-", "_")
    if style in _STYLE_PRESET_TO_GENRE:
        return _STYLE_PRESET_TO_GENRE[style]
    return "通用"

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
    "大娘",
    "阿娘",
    "老娘",
    "娘亲",
    "姐姐",
    "大姐",
    "妈妈",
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
    "师哥",
    "公子",
    "少爷",
    "大哥",
    "哥哥",
    "老爹",
    "爹爹",
    "阿爸",
    "爸爸",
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
    r"(?:看|望|向|对|朝|给|把|被|同|和|跟|替|冲|问|答|"
    r"牵|扶|拉|推|抱|盯|瞥|拍|拦|救|杀|追|叫|唤|劝|骂|打|瞪|扫)"
    r"(?:了|过|着)?\s*(?:她|他)"
)
_OBJECT_PREPOSITION_PREFIX_RE = re.compile(
    r"(?:看|望|向|对|朝|给|把|被|同|和|跟|替|冲|问|答|"
    r"牵|扶|拉|推|抱|盯|瞥|拍|拦|救|杀|追|叫|唤|劝|骂|打|瞪|扫)"
    r"(?:了|过|着)?\s*$"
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

# High-intensity / special-vocal markers that make an emotion instruction worth
# keeping even when it also contains a normally neutral word.
_EMOTION_PROTECTIVE_MARKERS: tuple[str, ...] = (
    "低沉",
    "压抑",
    "怒",
    "吼",
    "喝",
    "咆哮",
    "哭",
    "泣",
    "哽咽",
    "颤",
    "冷笑",
    "嗤笑",
    "嘲讽",
    "讥讽",
    "戏谑",
    "耳语",
    "轻声",
    "低声",
    "压低",
    "紧张",
    "惊恐",
    "骇然",
    "惊怒",
    "慌",
    "兴奋",
    "激动",
    "狂喜",
    "焦急",
    "嘶",
    "咬牙",
    "愤",
    "悲",
    "哀",
    "绝望",
    "凶狠",
    "阴冷",
    "冰冷",
    "温柔",
    "撒娇",
    "媚",
    "俏皮",
)

_STRICT_NEUTRAL_EMOTIONS: frozenset[str] = frozenset(
    {
        "语调平缓克制，冷静沉稳",
        "语调平缓克制",
        "冷静沉稳",
        "平静",
        "淡淡",
        "平缓",
        "正常",
        "自然",
        "平淡",
        "平淡随意",
        "面无表情",
        "语气平淡",
        "普通陈述",
        "客观陈述",
        "冷静分析",
        "若有所思",
        "理所当然",
        "不以为然",
        "随口一说",
        "随口询问",
        "好奇追问",
        "疑惑追问",
        "疑惑询问",
        "关切询问",
        "平静回应",
        "淡淡回应",
        "平静地",
        "淡淡地",
        "平缓地",
        "语气平静",
        "语气平缓",
        "冷静",
        "沉稳",
    }
)

# Backwards-compatible alias for callers that imported the old constant.
_NEUTRAL_EMOTIONS = _STRICT_NEUTRAL_EMOTIONS

# V3 only blocks words that carry no audible difference at all; mild attitudes
# (调侃, 无奈, 警惕 ...) are kept so they can drive the mild CFG lane.
_V3_NEUTRAL_EMOTIONS: frozenset[str] = frozenset(
    {
        "平静",
        "正常",
        "自然",
        "普通陈述",
        "客观陈述",
        "面无表情",
        "淡淡",
        "平缓",
        "平淡",
        "语气平静",
        "语气平缓",
        "语气平淡",
        "平静地",
        "淡淡地",
        "平缓地",
        "平静回应",
        "淡淡回应",
        "语调平缓克制，冷静沉稳",
        "语调平缓克制",
        "冷静沉稳",
    }
)

_EMOTION_TRIM_CHARS = " \t\r\n，。！？、；：,.!?;:·~～“”\"'()（）【】[]"

_CLAUSE_SPLIT_RE = re.compile(r"[，。！？、；：,.!?;:\s]+")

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
    ("粗犷", "浑厚", "豪爽", "大汉", "沙哑", "莽撞", "战将", "豪迈"),
    (
        "阴柔",
        "诡谲",
        "谋士",
        "城府",
        "算计",
        "邪魅",
        "阴沉",
        "反派",
        "狡黠",
    ),
    ("妩媚", "慵懒", "妖女", "戏谑", "风情", "魅惑", "妖娆"),
    ("干练", "利落", "强势", "女强", "飒爽", "英气", "果断"),
    ("儒雅", "书生", "公子", "清润", "温润", "文雅"),
    ("桀骜", "轻狂", "纨绔", "傲慢", "挑衅", "张扬", "嚣张"),
)

_CAST_SNAKE_ALIASES = {
    "voiceId": "voice_id",
    "voiceName": "voice_name",
    "lockedByUser": "locked_by_user",
    "lineCount": "line_count",
    "lastSeenChapterIndex": "last_seen_chapter_index",
    "ageGroup": "age_group",
}

# Generic walk-on roles ("黑袍老者", "店小二", "粗豪大汉") are chapter-local:
# they may take part in the same-chapter voice mutex but must not be written
# into the persistent cast list.
_MINOR_ROLE_MARKERS: tuple[str, ...] = (
    "老者",
    "老人",
    "大汉",
    "壮汉",
    "汉子",
    "妇人",
    "小二",
    "掌柜",
    "侍卫",
    "护卫",
    "士兵",
    "兵丁",
    "弟子",
    "喽啰",
    "随从",
    "路人",
    "车夫",
    "船夫",
    "伙计",
    "摊贩",
    "黑衣人",
    "黑袍人",
    "蒙面人",
    "众人",
    "百姓",
    "村民",
    "管家",
    "丫鬟",
    "小厮",
)

_STAGE_A_BODY_LIMIT = 8000
_STAGE_A_BATCH_LIMIT = 6000
_GAP_FILL_LIMIT = 30
_GAP_FILL_BATCH = 15

_LLM_STAGE_A = "stage_a"
_LLM_STAGE_B = "stage_b"


# ---------------------------------------------------------------------------
# Small coercion helpers
# ---------------------------------------------------------------------------
def compute_segment_seed(book_hash: str, chapter_index: int, span_index: int) -> int:
    """Deterministic per-span synthesis seed derived from its reading identity."""
    raw = f"{book_hash}:{chapter_index}:{span_index}".encode("utf-8")
    digest = hashlib.blake2b(raw, digest_size=4).digest()
    return (int.from_bytes(digest, "big") % 2_000_000_000) + 1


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
    if text in {"child", "kid", "童声", "儿童", "孩童", "幼童"}:
        return "child"
    if text in {"elder", "old", "senior", "老年", "长者", "老人"}:
        return "elder"
    if text in {"youth", "young", "teen", "少年", "青年", "少女"}:
        return "youth"
    if text in {"middle", "mid", "中年", "大叔"}:
        return "middle"
    if text in {"adult", "mature", "成年"}:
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
            "青年",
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


_STRICT_RULE_INVALID_EXACT = frozenset({"又", "边", "那", "难"})

_STRICT_RULE_NON_NAME_FRAGMENTS = (
    "诧异",
    "解释",
    "立即",
    "继续",
    "试探",
    "摇头",
    "转口",
    "深吸",
    "放缓",
    "语速",
    "随后",
    "这时候",
    "但是",
    "按理",
    "直接",
    "隔门",
    "你知",
    "第二次",
    "口气",
)

_EPHEMERAL_DISALLOWED_TITLES = frozenset(
    {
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
        "声音",
        "男声",
        "女声",
        "心声",
        "人物对白",
        "对白",
    }
)


def _is_ephemeral_minor_title(raw: Any) -> bool:
    """True when ``raw`` is a generic walk-on title rather than garbage text."""
    if raw is None:
        return False
    cleaned = str(raw).strip().strip(
        '"“”「」『』：:，,。. \t()（）'
    )
    if not (1 <= len(cleaned) <= 8):
        return False
    if cleaned in _EPHEMERAL_DISALLOWED_TITLES:
        return False
    if any(cleaned.endswith(suffix) for suffix in _SPEECH_VERB_SUFFIXES):
        return False
    if any(fragment in cleaned for fragment in _NON_NAME_FRAGMENTS):
        return False
    if any(fragment in cleaned for fragment in _STRICT_RULE_NON_NAME_FRAGMENTS):
        return False
    if not any(char.isalpha() for char in cleaned):
        return False
    return _is_generic_minor_name(cleaned) or cleaned in _INVALID_SPEAKERS


def sanitize_character_name(
    raw: Any, *, strict_rule: bool = False
) -> str | None:
    """Return a plausible character name or ``None`` for pronouns/fragments."""
    if raw is None:
        return None
    cleaned = str(raw).strip().strip(
        '"“”「」『』：:，,。. \t()（）'
    )
    max_len = 4 if strict_rule else 8
    if not (1 <= len(cleaned) <= max_len):
        return None
    if cleaned in _INVALID_SPEAKERS:
        return None
    if any(cleaned.endswith(suffix) for suffix in _SPEECH_VERB_SUFFIXES):
        return None
    if any(fragment in cleaned for fragment in _NON_NAME_FRAGMENTS):
        return None
    if strict_rule:
        if cleaned in _STRICT_RULE_INVALID_EXACT:
            return None
        if any(
            fragment in cleaned
            for fragment in _STRICT_RULE_NON_NAME_FRAGMENTS
        ):
            return None
    if not any(char.isalpha() for char in cleaned):
        return None
    return cleaned


@dataclass
class _StageACharacter:
    """One character card extracted by Stage A."""

    name: str
    aliases: list[str] = field(default_factory=list)
    gender: str = "U"
    gender_confidence: float = 0.0
    gender_evidence: str = ""
    age_group: str = ""
    persona: str = ""
    persona_tags: list[str] = field(default_factory=list)
    timbre_tags: list[str] = field(default_factory=list)
    role_importance: str = ""
    is_minor: bool = False
    voice_id: str = ""
    ephemeral: bool = False


_CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}
_CONFIDENCE_SCORE_ALIASES = {
    "high": 0.9,
    "medium": 0.6,
    "low": 0.2,
    "高": 0.9,
    "中": 0.6,
    "低": 0.2,
}


def _normalize_confidence_level(value: Any) -> str:
    """Normalize a Stage A confidence into ``low``/``medium``/``high``."""
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"high", "高", "高置信", "高置信度"}:
            return "high"
        if text in {"medium", "中", "中等", "中置信", "中置信度"}:
            return "medium"
        if text in {"low", "低", "低置信", "低置信度"}:
            return "low"
        try:
            number = float(text)
        except ValueError:
            return "low"
    elif isinstance(value, bool) or value is None:
        return "low"
    else:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return "low"
    if number != number:  # NaN
        return "low"
    if number >= 0.8:
        return "high"
    if number >= 0.5:
        return "medium"
    return "low"


def _coerce_float_value(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, str):
        mapped = _CONFIDENCE_SCORE_ALIASES.get(value.strip().lower())
        if mapped is not None:
            return mapped
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return max(0.0, min(1.0, number))


def _coerce_vote_int(value: Any) -> int:
    """Coerce a persisted gender-vote value into a non-negative integer."""
    if isinstance(value, bool):
        return 0
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        try:
            return max(int(float(value)), 0)
        except (TypeError, ValueError, OverflowError):
            return 0


def _merge_unique_tags(*groups: Any) -> list[str]:
    """Merge tag sequences preserving first-seen order."""
    merged: list[str] = []
    for group in groups:
        for raw in _as_str_list(group):
            if raw not in merged:
                merged.append(raw)
    return merged


def _coerce_bool_value(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {
        "true",
        "1",
        "yes",
        "y",
        "是",
        "龙套",
        "minor",
    }


def _explicitly_false(value: Any) -> bool:
    """Only an explicit false-like value counts; a missing key does not."""
    if value is None:
        return False
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return not bool(value)
    return str(value).strip().lower() in {"false", "0", "no", "n", "否"}


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[、,，/;；\s]+", value)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        parts = [str(item) for item in value]
    else:
        return []
    result: list[str] = []
    for part in parts:
        text = part.strip()
        if text and text not in result:
            result.append(text)
    return result


def _is_generic_minor_name(name: str) -> bool:
    return any(marker in (name or "") for marker in _MINOR_ROLE_MARKERS)


_ROLE_IMPORTANCE_RANK = {"": 0, "minor": 1, "supporting": 2, "lead": 3}


def _normalize_role_importance(value: Any) -> str:
    text = _as_str(value).strip().lower()
    if text in {"lead", "main", "protagonist", "主角", "主要"}:
        return "lead"
    if text in {"supporting", "support", "配角", "次要"}:
        return "supporting"
    if text in {"minor", "cameo", "龙套", "临时", "路人"}:
        return "minor"
    return ""


def _coerce_stage_a_card(raw: Any) -> _StageACharacter | None:
    if not isinstance(raw, Mapping):
        return None
    name = sanitize_character_name(
        _attr(raw, "name", "speaker", "character", default="")
    )
    if name is None:
        return None
    aliases: list[str] = []
    for raw_alias in _as_str_list(_attr(raw, "aliases", "alias", default=[])):
        clean = sanitize_character_name(raw_alias)
        if clean is None or clean == name:
            continue
        if clean not in aliases:
            aliases.append(clean)
    is_minor = _coerce_bool_value(_attr(raw, "is_minor", "isMinor", default=False))
    role_importance = _normalize_role_importance(
        _attr(
            raw,
            "role_importance",
            "roleImportance",
            "importance",
            "role",
            default="",
        )
    )
    if not role_importance and is_minor:
        role_importance = "minor"
    if role_importance == "minor":
        is_minor = True
    return _StageACharacter(
        name=name,
        aliases=aliases,
        gender=_normalize_gender(_attr(raw, "gender", "genderHint", default="")),
        gender_confidence=_coerce_float_value(
            _attr(raw, "gender_confidence", "genderConfidence", default=0.0)
        ),
        gender_evidence=_as_str(
            _attr(raw, "gender_evidence", "genderEvidence", default="")
        ),
        age_group=_normalize_age(_attr(raw, "age", "ageGroup", default="")),
        persona=_as_str(_attr(raw, "persona", default="")),
        persona_tags=_as_str_list(
            _attr(raw, "persona_tags", "personaTags", default=[])
        ),
        timbre_tags=_as_str_list(
            _attr(raw, "timbre_tags", "timbreTags", "timbre", default=[])
        ),
        role_importance=role_importance,
        is_minor=is_minor,
        voice_id=_as_str(_attr(raw, "voice_id", "voiceId", default="")),
        ephemeral=(
            is_minor
            or role_importance == "minor"
            or _is_generic_minor_name(name)
        ),
    )


def _card_name_keys(card: _StageACharacter) -> set[str]:
    return {card.name.casefold(), *(alias.casefold() for alias in card.aliases)}


def _merge_stage_a_card(target: _StageACharacter, other: _StageACharacter) -> None:
    """Merge ``other`` into ``target``, preferring the most complete name."""
    primary = target.name
    if (
        other.name.casefold() != target.name.casefold()
        and len(other.name) > len(primary)
    ):
        primary = other.name
    aliases: list[str] = []
    seen: set[str] = {primary.casefold()}
    for raw_name in (
        target.name,
        *target.aliases,
        other.name,
        *other.aliases,
    ):
        clean = (raw_name or "").strip()
        if not clean or clean.casefold() in seen:
            continue
        seen.add(clean.casefold())
        aliases.append(clean)
    target.name = primary
    target.aliases = aliases

    if other.gender in {"M", "F"} and (
        target.gender not in {"M", "F"}
        or other.gender_confidence > target.gender_confidence
    ):
        target.gender = other.gender
        target.gender_evidence = other.gender_evidence
    target.gender_confidence = max(
        target.gender_confidence, other.gender_confidence
    )
    if other.age_group and (
        not target.age_group
        or (
            target.age_group == "adult"
            and other.age_group in {"child", "youth", "middle", "elder"}
        )
    ):
        target.age_group = other.age_group
    if not target.persona and other.persona:
        target.persona = other.persona
    for tag in other.persona_tags:
        if tag not in target.persona_tags:
            target.persona_tags.append(tag)
    for tag in other.timbre_tags:
        if tag not in target.timbre_tags:
            target.timbre_tags.append(tag)
    if _ROLE_IMPORTANCE_RANK.get(other.role_importance, 0) > (
        _ROLE_IMPORTANCE_RANK.get(target.role_importance, 0)
    ):
        target.role_importance = other.role_importance
    target.is_minor = target.is_minor or other.is_minor
    target.ephemeral = target.ephemeral or other.ephemeral
    if not target.voice_id and other.voice_id:
        target.voice_id = other.voice_id


def _merge_stage_a_cards(
    cards: Sequence[_StageACharacter],
) -> list[_StageACharacter]:
    """Merge duplicate/alias character cards across Stage A batches."""
    merged: list[_StageACharacter] = []
    for card in cards:
        keys = _card_name_keys(card)
        matches = [item for item in merged if keys & _card_name_keys(item)]
        if not matches:
            merged.append(card)
            continue
        target = matches[0]
        _merge_stage_a_card(target, card)
        for extra in matches[1:]:
            _merge_stage_a_card(target, extra)
            merged.remove(extra)
    return merged


def _entry_matches_names(entry: CastEntry, names: Collection[str]) -> bool:
    wanted = {name.casefold() for name in names if name}
    if entry.name.casefold() in wanted:
        return True
    return any(alias.casefold() in wanted for alias in entry.aliases)


def _canonical_speaker(name: str, alias_map: Mapping[str, str] | None) -> str:
    if not name or not alias_map:
        return name
    if name in alias_map:
        return alias_map[name]
    folded = name.casefold()
    for alias, canonical in alias_map.items():
        if alias.casefold() == folded:
            return canonical
    return name


def _split_stage_a_batches(body_text: str) -> list[str]:
    """Split an over-long chapter at natural paragraph boundaries."""
    text = (body_text or "").strip()
    if not text:
        return []
    if len(text) <= _STAGE_A_BODY_LIMIT:
        return [text]

    paragraphs = [line for line in text.split("\n") if line.strip()]
    batches: list[str] = []
    current: list[str] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        if current:
            batches.append("\n".join(current))
            current = []
            current_len = 0

    for paragraph in paragraphs:
        remaining = paragraph
        while len(remaining) > _STAGE_A_BATCH_LIMIT:
            flush()
            batches.append(remaining[:_STAGE_A_BATCH_LIMIT])
            remaining = remaining[_STAGE_A_BATCH_LIMIT:]
        if not remaining:
            continue
        extra = len(remaining) + (1 if current else 0)
        if current and current_len + extra > _STAGE_A_BATCH_LIMIT:
            flush()
        current.append(remaining)
        current_len += len(remaining) + (1 if len(current) > 1 else 0)
    flush()
    return batches


def _strip_markdown_json(text: str) -> str:
    cleaned = (text or "").strip()
    if "```" not in cleaned:
        return cleaned
    cleaned = re.sub(r"```[a-zA-Z0-9_-]*\s*", "", cleaned)
    return cleaned.replace("```", "").strip()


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


def _is_neutral_emotion(
    emotion: str, *, enable_mild_emotions: bool = False
) -> bool:
    """Whether an emotion instruction is flat enough to be dropped.

    Neutral/flat instructions are cleared so they never push narration or
    ordinary dialogue onto the expressive CFG lane.  Any high-intensity or
    special-vocal marker keeps the instruction, even when a neutral word such
    as ``克制`` also appears.  When ``enable_mild_emotions`` is true the
    narrower V3 list is used so mild attitudes survive for the mild CFG lane.
    """
    if not emotion:
        return True
    text = str(emotion).strip()
    if not text:
        return True
    if any(marker in text for marker in _EMOTION_PROTECTIVE_MARKERS):
        return False
    cleaned = text.strip(_EMOTION_TRIM_CHARS)
    if not cleaned:
        return True
    neutral_emotions = (
        _V3_NEUTRAL_EMOTIONS if enable_mild_emotions else _STRICT_NEUTRAL_EMOTIONS
    )
    if cleaned in neutral_emotions:
        return True
    clauses = [clause for clause in _CLAUSE_SPLIT_RE.split(cleaned) if clause]
    return bool(clauses) and all(
        clause in neutral_emotions for clause in clauses
    )


# At most this many characters are described to the LLM; the full cast is
# still handed to ``_resolve_all`` so inactive characters are never dropped.
_MAX_LLM_CAST = 24
_RECENT_CHAPTER_WINDOW = 5

_GENDER_LABELS = {"M": "男", "F": "女", "U": "中性"}
_AGE_LABELS = {
    "child": "儿童",
    "youth": "青年",
    "adult": "成年",
    "middle": "中年",
    "elder": "老年",
}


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
    tags: tuple[str, ...] = ()
    is_narrator: bool = False
    timbre_tags: tuple[str, ...] = ()
    persona_tags: tuple[str, ...] = ()
    genres: tuple[str, ...] = ()
    category: str = ""
    installed: bool = True
    sample_url: str = ""
    registry_source: str = ""
    pack_name: str = ""


def _coerce_voice(raw: Any, index: int = 0) -> _VoiceInfo | None:
    voice_id = _as_str(_attr(raw, "voice_id", "voiceId", "id"))
    if not voice_id:
        return None
    name = _as_str(_attr(raw, "name", "voice_name", "voiceName"), voice_id)
    description = _as_str(_attr(raw, "description", "desc"))
    category = _as_str(_attr(raw, "category", default=""))
    voice_type = _as_str(
        _attr(raw, "voice_type", "voiceType", "category", "type"), "personal"
    )
    raw_gender = _attr(raw, "gender", "gender_hint", "genderHint", default=None)
    raw_age = _attr(raw, "ageGroup", "age_group", "age", default=None)
    tags = tuple(_as_str_list(_attr(raw, "tags", default=[])))
    is_narrator = _coerce_bool_value(
        _attr(raw, "is_narrator", "isNarrator", default=False)
    )
    raw_timbre = _as_str_list(
        _attr(raw, "timbre_tags", "timbreTags", default=[])
    )
    raw_persona = _as_str_list(
        _attr(raw, "persona_tags", "personaTags", default=[])
    )
    raw_genres = _as_str_list(_attr(raw, "genres", "genre", default=[]))
    if not (raw_timbre and raw_persona and raw_genres):
        try:
            from ..store.voice_store import _infer_legacy_multidim_tags

            inferred = _infer_legacy_multidim_tags(
                tags, raw_timbre, raw_persona, raw_genres
            )
        except Exception:  # pragma: no cover - legacy import guard
            inferred = (
                raw_timbre,
                raw_persona,
                raw_genres,
            )
        raw_timbre, raw_persona, raw_genres = inferred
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
        tags=tags,
        is_narrator=is_narrator,
        timbre_tags=tuple(raw_timbre),
        persona_tags=tuple(raw_persona),
        genres=tuple(raw_genres),
        category=category,
        installed=_coerce_bool_value(
            _attr(raw, "installed", default=True)
        ),
        sample_url=_as_str(_attr(raw, "sample_url", "sampleUrl", default="")),
        registry_source=_as_str(
            _attr(raw, "registry_source", "registrySource", default="")
        ),
        pack_name=_as_str(_attr(raw, "pack_name", "packName", default="")),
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


_SYSTEM_AI_VOICE_MARKERS = ("系统", "机械", "电子", "ai")
_SYSTEM_AI_CHARACTER_MARKERS = (
    "系统",
    "机械",
    "电子",
    "ai",
    "提示音",
    "播报",
    "智脑",
    "人工智能",
    "天道提示",
    "面板",
)
_ELDER_FALLBACK_VOICE_IDS = frozenset(
    {
        "char_m_adult_uncle",
        "char_m_adult_cold",
        "char_f_adult_capable",
        "char_f_adult_gentle",
    }
)
_ELDER_FALLBACK_CUES = ("沉稳", "成熟", "冷", "温润")


def _has_modern_char_voices(voices: Sequence[_VoiceInfo]) -> bool:
    return any(
        voice.voice_id.lower().startswith(("char_", "reg_"))
        for voice in voices
    )


def _is_legacy_voc_voice(voice: _VoiceInfo) -> bool:
    return voice.voice_id.lower().startswith("voc_")


def _is_narrator_voice(voice: _VoiceInfo) -> bool:
    """Return True when a voice is reserved for narration.

    Narrator voices must never enter the character candidate pool, even when
    they are not the currently configured ``narrator_id``.
    """
    if voice.is_narrator:
        return True
    voice_id = (voice.voice_id or "").lower()
    if voice_id.startswith("narr_") or "narrator" in voice_id:
        return True
    if "旁白" in (voice.name or "") or "旁白" in voice.tags:
        return True
    return "播音" in voice.tags


def _is_system_ai_voice(voice: _VoiceInfo) -> bool:
    if (voice.voice_id or "").lower() == "char_u_system_ai":
        return True
    text = " ".join(
        (voice.name or "", voice.description or "", *voice.tags)
    ).casefold()
    return any(marker in text for marker in _SYSTEM_AI_VOICE_MARKERS)


def _is_system_ai_character(
    name: str, persona: str = "", tags: Sequence[str] = ()
) -> bool:
    text = " ".join((name or "", persona or "", *tags)).casefold()
    return any(marker in text for marker in _SYSTEM_AI_CHARACTER_MARKERS)


# ---------------------------------------------------------------------------
# Deterministic multidimensional voice scoring
# ---------------------------------------------------------------------------
_AGE_ORDER = {
    "child": 0,
    "youth": 1,
    "adult": 2,
    "middle": 3,
    "elder": 4,
}

_PERSONA_TAG_WEIGHT = 16
_PERSONA_TAG_CAP = 48
_TIMBRE_TAG_WEIGHT = 14
_TIMBRE_TAG_CAP = 42


@dataclass
class ScoredVoiceCandidate:
    """One scored voice, with human-readable scoring reasons."""

    voice_id: str
    name: str
    gender: str
    age_group: str
    score: int
    reasons: list[str] = field(default_factory=list)
    occupied_by: list[str] = field(default_factory=list)
    installed: bool = True
    sample_url: str = ""
    registry_source: str = ""
    pack_name: str = ""
    voice: _VoiceInfo = field(
        default_factory=lambda: _VoiceInfo(voice_id="", name="")
    )


def _tag_key(value: Any) -> str:
    return _as_str(value).strip().casefold()


def _voice_tag_keys(voice: _VoiceInfo, *fields: str) -> set[str]:
    keys: set[str] = set()
    for raw in voice.tags:
        key = _tag_key(raw)
        if key:
            keys.add(key)
    for field_name in fields:
        for raw in getattr(voice, field_name, ()) or ():
            key = _tag_key(raw)
            if key:
                keys.add(key)
    return keys


def _score_voice_dimensions(
    voice: _VoiceInfo,
    *,
    age_group: str = "adult",
    persona: str = "",
    persona_tags: Sequence[str] = (),
    timbre_tags: Sequence[str] = (),
    chapter_genre: str = "",
    elder_fallback: bool = False,
    allow_dialect: bool = False,
    persona_tag_weight: int = _PERSONA_TAG_WEIGHT,
    persona_tag_cap: int = _PERSONA_TAG_CAP,
) -> tuple[int, list[str]]:
    """Score a voice against a character profile, without mutex/history."""
    value = 0
    reasons: list[str] = []

    if voice.voice_type == "personal":
        value += 10

    desired_age = _normalize_age(age_group) or "adult"
    voice_age = _normalize_age(voice.age_group) or "adult"
    distance = abs(
        _AGE_ORDER.get(desired_age, _AGE_ORDER["adult"])
        - _AGE_ORDER.get(voice_age, _AGE_ORDER["adult"])
    )
    if distance == 0:
        value += 28
        reasons.append("年龄段精确匹配")
    elif distance == 1:
        value += 10
        reasons.append("相邻年龄段适配")
    else:
        value -= 40

    character_persona_tags = _as_str_list(persona_tags)
    if character_persona_tags:
        voice_persona_keys = _voice_tag_keys(voice, "persona_tags")
        hit_count = 0
        for tag in character_persona_tags:
            if hit_count * persona_tag_weight >= persona_tag_cap:
                break
            if _tag_key(tag) in voice_persona_keys:
                value += persona_tag_weight
                hit_count += 1
                reasons.append(f"命中气质：{tag}")

    character_timbre_tags = _as_str_list(timbre_tags)
    if character_timbre_tags:
        voice_timbre_keys = _voice_tag_keys(voice, "timbre_tags")
        hit_count = 0
        for tag in character_timbre_tags:
            if hit_count * _TIMBRE_TAG_WEIGHT >= _TIMBRE_TAG_CAP:
                break
            if _tag_key(tag) in voice_timbre_keys:
                value += _TIMBRE_TAG_WEIGHT
                hit_count += 1
                reasons.append(f"命中质感：{tag}")

    genre = _normalize_genre(chapter_genre, "")
    if genre and genre != "通用":
        voice_genres = _voice_tag_keys(voice, "genres")
        if _tag_key(genre) in voice_genres:
            value += 12
            reasons.append(f"题材匹配：{genre}")

    if elder_fallback and (
        voice.voice_id in _ELDER_FALLBACK_VOICE_IDS
        or any(cue in (voice.description or "") for cue in _ELDER_FALLBACK_CUES)
    ):
        value += 8

    if not allow_dialect and _is_regional_dialect(voice.name, voice.description):
        value -= 15

    if desired_age in {"adult", "middle"}:
        avoid_text = " ".join(
            (voice.name or "", voice.description or "", *voice.tags)
        )
        if "奶气" in avoid_text or "猫娘" in avoid_text:
            value -= 18

    if persona or persona_tags:
        character_text = f"{persona} {' '.join(_as_str_list(persona_tags))}"
        voice_text = " ".join(
            (
                voice.name or "",
                voice.description or "",
                *voice.tags,
                *voice.persona_tags,
                *voice.timbre_tags,
                *voice.genres,
            )
        )
        for group in _PERSONA_TRAITS:
            if any(trait in character_text for trait in group) and any(
                trait in voice_text for trait in group
            ):
                value += 18
    return value, reasons


def _coerce_scoring_voice(raw: Any, index: int) -> _VoiceInfo | None:
    if isinstance(raw, _VoiceInfo):
        return raw if raw.voice_id else None
    return _coerce_voice(raw, index)


def _cast_line_count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def rank_voices_for_character(
    voices: Sequence[Any],
    *,
    gender: str = "U",
    age_group: str = "adult",
    persona: str = "",
    persona_tags: Sequence[str] = (),
    timbre_tags: Sequence[str] = (),
    chapter_genre: str = "",
    narrator_id: str = "",
    exclude_ids: Collection[str] = (),
    chapter_used_voices: Collection[str] | Mapping[str, Sequence[str]] = (),
    cast: Sequence[Any] = (),
    used_counts: Mapping[str, int] | None = None,
    is_system_character: bool = False,
    allow_legacy: bool = False,
    elder_fallback: bool = False,
    child_fallback: bool = False,
    include_mutex_penalty: bool = True,
    limit: int | None = None,
) -> list[ScoredVoiceCandidate]:
    """Rank usable voices for one character using deterministic weights.

    Hard gates (narrator / system / legacy / gender) are applied first; every
    surviving voice is then scored across age, persona, timbre, genre and the
    V2 guards.  Same-chapter reuse is only a (very large) penalty so a caller
    can still fall back when the same-gender pool is exhausted.
    """
    del child_fallback  # kept for call-site compatibility; adjacent age covers it
    normalized: list[_VoiceInfo] = []
    for index, raw in enumerate(voices):
        voice = _coerce_scoring_voice(raw, index)
        if voice is not None:
            normalized.append(voice)

    narrator = _as_str(narrator_id).strip()
    modern_present = _has_modern_char_voices(normalized)
    desired_gender = _normalize_gender(gender)
    pool: list[_VoiceInfo] = []
    for voice in normalized:
        if voice.voice_id == narrator or _is_narrator_voice(voice):
            continue
        is_system_voice = _is_system_ai_voice(voice)
        if is_system_character:
            if desired_gender == "U" and not is_system_voice:
                continue
        elif is_system_voice:
            continue
        if (
            not allow_legacy
            and modern_present
            and _is_legacy_voc_voice(voice)
        ):
            continue
        pool.append(voice)

    if desired_gender in {"M", "F"}:
        exact = [voice for voice in pool if voice.gender == desired_gender]
        if exact:
            pool = exact
        else:
            pool = [voice for voice in pool if voice.gender == "U"]
    elif is_system_character:
        system_pool = [voice for voice in pool if _is_system_ai_voice(voice)]
        if system_pool:
            pool = system_pool

    exclude_set = {str(item) for item in exclude_ids if _as_str(item)}
    used_names: dict[str, list[str]] = {}
    if isinstance(chapter_used_voices, Mapping):
        for raw_id, raw_names in chapter_used_voices.items():
            voice_id = _as_str(raw_id)
            if not voice_id:
                continue
            names = used_names.setdefault(voice_id, [])
            if isinstance(raw_names, str):
                raw_values: Sequence[Any] = [raw_names]
            elif isinstance(raw_names, Sequence):
                raw_values = raw_names
            else:
                raw_values = []
            for raw_name in raw_values:
                name = _as_str(raw_name)
                if name and name not in names:
                    names.append(name)
    else:
        for raw_id in chapter_used_voices:
            voice_id = _as_str(raw_id)
            if voice_id:
                used_names.setdefault(voice_id, [])
    blocked = exclude_set | set(used_names)

    cast_names: dict[str, list[str]] = {}
    cast_entries: list[tuple[str, int, list[str]]] = []
    for entry in cast:
        voice_id = _as_str(
            _attr(entry, "voice_id", "voiceId", default="")
        )
        name = _as_str(_attr(entry, "name", default=""))
        line_count = _cast_line_count(
            _attr(entry, "lineCount", "line_count", default=0)
        )
        cast_entries.append((voice_id, line_count, [name] if name else []))
        if voice_id and name:
            names = cast_names.setdefault(voice_id, [])
            if name not in names:
                names.append(name)

    scored: list[tuple[ScoredVoiceCandidate, int]] = []
    for order, voice in enumerate(pool):
        value, reasons = _score_voice_dimensions(
            voice,
            age_group=age_group,
            persona=persona,
            persona_tags=persona_tags,
            timbre_tags=timbre_tags,
            chapter_genre=chapter_genre,
            elder_fallback=elder_fallback,
            allow_dialect=(
                "方言" in (persona or "") or "口音" in (persona or "")
            ),
        )
        occupied_by: list[str] = []
        if include_mutex_penalty and voice.voice_id in blocked:
            value -= 10000
            for name in used_names.get(voice.voice_id, ()):
                if name not in occupied_by:
                    occupied_by.append(name)
            for name in cast_names.get(voice.voice_id, ()):
                if name not in occupied_by:
                    occupied_by.append(name)
            reason = "同章音色已被占用"
            if occupied_by:
                reason += "：" + "、".join(occupied_by)
            reasons.append(reason)

        if cast_entries:
            for voice_id, line_count, _names in cast_entries:
                if not voice_id or voice_id != voice.voice_id:
                    continue
                value -= 60 if line_count >= 10 else 20
        elif used_counts:
            try:
                count = int(used_counts.get(voice.voice_id, 0) or 0)
            except (TypeError, ValueError):
                count = 0
            if count > 0:
                value -= 20 * count

        scored.append(
            (
                ScoredVoiceCandidate(
                    voice_id=voice.voice_id,
                    name=voice.name,
                    gender=voice.gender,
                    age_group=voice.age_group,
                    score=value,
                    reasons=reasons,
                    occupied_by=occupied_by,
                    installed=voice.installed,
                    sample_url=voice.sample_url,
                    registry_source=voice.registry_source,
                    pack_name=voice.pack_name,
                    voice=voice,
                ),
                order,
            )
        )

    scored.sort(key=lambda item: (-item[0].score, item[1]))
    result = [candidate for candidate, _order in scored]
    if limit is not None:
        return result[: max(0, int(limit))]
    return result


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
    votes = {"child": 0, "youth": 0, "adult": 0, "middle": 0, "elder": 0}
    for index, span in members:
        age_group = _normalize_age(span.age_group)
        if age_group not in votes:
            continue
        # Rule-layer fallback always says "adult"; only trust it when the LLM
        # itself asserted that age, so a specific age is never overwritten.
        if age_group == "adult" and index not in llm_indices:
            continue
        votes[age_group] += _vote_weight(index, llm_indices)
    best_age = ""
    best_votes = 0
    tied = False
    for age_group in ("child", "youth", "adult", "middle", "elder"):
        total = votes[age_group]
        if total > best_votes:
            best_age = age_group
            best_votes = total
            tied = False
        elif total == best_votes and total > 0:
            tied = True
    if not best_age or tied:
        return ""
    return best_age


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
        self.last_alias_merges: list[tuple[str, str]] = []
        self._llm_success_windows = 0
        self._llm_total_windows = 0
        self._llm_truncated_responses = 0
        self._llm_dialogue_indices: set[int] = set()
        self._chapter_original_cast_state: dict[str, tuple[int, str, bool]] = {}
        self._last_llm_chapter_genre = ""
        self._chapter_genre = ""
        self._chapter_style_preset = "default"

    # -- public API -----------------------------------------------------
    async def direct_chapter(
        self,
        paragraphs: list[str] | None = None,
        chapter_title: str = "",
        available_voices: Sequence[Any] | None = None,
        book_cast: Sequence[Any] | None = None,
        default_voices: Mapping[str, str] | None = None,
        *,
        registry_voices: Sequence[Any] | None = None,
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
        self.last_alias_merges: list[tuple[str, str]] = []
        self._llm_success_windows = 0
        self._llm_total_windows = 0
        self._llm_truncated_responses = 0
        self._llm_dialogue_indices = set()
        self._llm_prompt_mode = _LLM_STAGE_B
        self._chapter_casting_prompt = ""
        self._stage_a_table: dict[str, _StageACharacter] = {}
        self._chapter_alias_map: dict[str, str] = {}
        self._last_llm_chapter_genre = ""
        self._chapter_genre = ""
        self._chapter_style_preset = style_preset or "default"

        cast: list[CastEntry] = []
        for raw in book_cast or []:
            entry = _coerce_cast(raw)
            if entry is not None:
                cast.append(entry)
        self._chapter_original_cast_state = {
            entry.name.casefold(): (
                entry.lineCount,
                (entry.persona or "").strip(),
                bool(entry.castStabilized),
            )
            for entry in cast
        }
        voices: list[_VoiceInfo] = []
        for index, raw in enumerate(available_voices or []):
            voice = _coerce_voice(raw, index)
            if voice is not None:
                voices.append(voice)
        remote_voices: list[_VoiceInfo] = []
        for index, raw in enumerate(registry_voices or []):
            voice = _coerce_voice(raw, index)
            if voice is not None:
                # The registry pool only ever contains on-demand (uninstalled)
                # online voices, regardless of what the caller serialised.
                voice.installed = False
                remote_voices.append(voice)
        defaults = dict(default_voices or {})

        annotated = [
            self._annotate_span(
                span,
                normalized,
                cast,
                style_preset,
                drama_mode,
                book_hash=book_hash,
                chapter_index=chapter_index,
                span_index=span_index,
            )
            for span_index, span in enumerate(intact)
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
                    paragraphs=normalized,
                    narrator_voice_id=narrator_voice_id,
                    narrator_voice_name=narrator_voice_name,
                    defaults=defaults,
                    remote_voices=remote_voices,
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
            remote_voices=remote_voices,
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
        *,
        book_hash: str = "",
        chapter_index: int = 0,
        span_index: int = 0,
    ) -> DirectedSpan:
        seed = compute_segment_seed(book_hash, chapter_index, span_index)
        style = _STYLE_INSTRUCTIONS.get(
            (style_preset or "default").strip().lower(), ""
        )
        narration_gating = bool(getattr(self.config, "narration_cfg_gating", True))
        filter_neutral = bool(getattr(self.config, "filter_neutral_emotions", True))
        is_dialogue = bool(span.is_dialogue)
        if drama_mode in _NARRATOR_MODES:
            is_dialogue = False

        paragraph = ""
        if 0 <= span.paragraph_index < len(paragraphs):
            paragraph = paragraphs[span.paragraph_index]

        if not is_dialogue:
            close_index = _utf16_to_index(paragraph, span.close_end_utf16)
            paragraph_tail = not paragraph[close_index:].strip()
            if narration_gating:
                emotion = ""
                vocal_tag = _leading_vocal_tag(span.text)
            else:
                inferred_emotion, cue_tag = _infer_emotion_from_text(span.text)
                emotion = style or inferred_emotion
                vocal_tag = _leading_vocal_tag(span.text) or cue_tag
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
                emotion=emotion,
                vocal_tag=vocal_tag,
                pause_after_ms=_infer_narration_pause(span.text, paragraph_tail),
                seed=seed,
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
                gender = _infer_gender_from_edge(
                    after, from_right=False, ignore_object_pronouns=True
                )

        if entry is not None and entry.ageGroup in {"elder", "youth"}:
            age_group = entry.ageGroup
        else:
            age_group = _infer_age_from_text(before)
            if age_group == "adult":
                age_group = _infer_age_from_text(after)

        emotion, cue_tag = _infer_emotion_from_text(combined)
        if not emotion and not narration_gating:
            emotion = style
        enable_mild_emotions = bool(
            getattr(self.config, "enable_mild_emotions", True)
        )
        if filter_neutral and _is_neutral_emotion(
            emotion, enable_mild_emotions=enable_mild_emotions
        ):
            emotion = ""
        vocal_tag = _leading_vocal_tag(span.inner_text) or cue_tag
        if emotion:
            if any(
                marker in emotion for marker in _EMOTION_PROTECTIVE_MARKERS
            ):
                emotion_level = "strong"
            elif enable_mild_emotions:
                emotion_level = "mild"
            else:
                emotion_level = "strong"
        else:
            emotion_level = ""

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
            emotion_level=emotion_level,
            vocal_tag=vocal_tag,
            seed=seed,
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
                    if not clean or clean not in context:
                        continue
                    search_end = len(context)
                    while search_end > 0:
                        pos = context.rfind(clean, 0, search_end)
                        if pos < 0:
                            break
                        if not _OBJECT_PREPOSITION_PREFIX_RE.search(
                            context[:pos]
                        ):
                            matches.append((pos, len(clean), entry.name))
                            break
                        search_end = pos
            if matches:
                matches.sort()
                return matches[-1][2]

            verb_matches = list(_SPEECH_VERB_RE.finditer(context))
            for match in reversed(verb_matches):
                clean = sanitize_character_name(
                    match.group(1), strict_rule=True
                )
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
        remote_voices: Sequence[_VoiceInfo] = (),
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
                        tags=voice.tags,
                        is_narrator=True,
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
        if not requested and remote_voices:
            # Local first: an explicitly locked narrator, a configured default
            # or any local narrator-like voice always wins.  Only a genuine
            # local gap falls back to the online registry narrator pool.
            for voice in voices:
                if voice.is_narrator or _is_narrator_voice(voice):
                    return voice
            for voice in remote_voices:
                if voice.is_narrator or _is_narrator_voice(voice):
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

    def _candidate_pool(
        self,
        voices: Sequence[_VoiceInfo],
        *,
        gender: str,
        is_system_character: bool,
        narrator_id: str = "",
    ) -> list[_VoiceInfo]:
        """Apply the hard casting gates and return the usable pool."""
        pool = [
            voice
            for voice in voices
            if voice.voice_id != narrator_id and not _is_narrator_voice(voice)
        ]
        if not is_system_character:
            # A non-system role must never receive an electronic/system voice,
            # even when that is the only voice left in the catalogue.
            pool = [voice for voice in pool if not _is_system_ai_voice(voice)]
        if _has_modern_char_voices(voices):
            modern = [voice for voice in pool if not _is_legacy_voc_voice(voice)]
            if modern:
                pool = modern
        if gender in {"M", "F"}:
            strict = [voice for voice in pool if voice.gender == gender]
            if strict:
                pool = strict
            else:
                neutral = [voice for voice in pool if voice.gender == "U"]
                if neutral:
                    pool = neutral
        elif is_system_character:
            system_pool = [voice for voice in pool if _is_system_ai_voice(voice)]
            if system_pool:
                pool = system_pool
        return pool

    def _voice_is_acceptable(
        self,
        voices: Sequence[_VoiceInfo],
        voice: _VoiceInfo | None,
        *,
        gender: str,
        is_system_character: bool,
        narrator_id: str,
        allow_legacy: bool = False,
    ) -> bool:
        if voice is None:
            return False
        if voice.voice_id == narrator_id or _is_narrator_voice(voice):
            return False
        if _is_system_ai_voice(voice):
            if not is_system_character:
                return False
        elif not _gender_compatible(voice.gender, gender, allow_unknown=False):
            return False
        if (
            not allow_legacy
            and _is_legacy_voc_voice(voice)
            and _has_modern_char_voices(voices)
        ):
            return False
        return True

    def _chapter_pool_exhausted(
        self,
        voices: Sequence[_VoiceInfo],
        *,
        gender: str,
        is_system_character: bool,
        narrator_id: str,
        blocked: Collection[str],
    ) -> bool:
        pool = self._candidate_pool(
            voices,
            gender=gender,
            is_system_character=is_system_character,
            narrator_id=narrator_id,
        )
        return bool(pool) and all(voice.voice_id in blocked for voice in pool)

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
        preselected_voice_id: str = "",
        exclude_ids: Collection[str] = (),
        chapter_used_voices: Collection[str] = (),
        remote_voices: Sequence[_VoiceInfo] = (),
    ) -> _VoiceInfo:
        """Resolve one character's voice for the chapter.

        Priority: user lock -> existing valid binding -> Stage A preselection
        -> LLM suggestion -> heuristic pick -> ``defaultVoices`` as the *final*
        fallback only.
        """
        gender = (
            entry.gender
            if entry.gender in {"M", "F"}
            else (span.gender if span.gender in {"M", "F"} else "U")
        )
        age_group = entry.ageGroup or span.age_group or "adult"
        persona = entry.persona or span.persona
        persona_tags = tuple(
            _merge_unique_tags(
                _attr(entry, "personaTags", default=[]),
                _attr(entry, "tags", default=[]),
            )
        )
        timbre_tags = tuple(
            _as_str_list(_attr(entry, "timbreTags", "timbre_tags", default=[]))
        )
        is_system_character = _is_system_ai_character(
            entry.name, persona, persona_tags
        )
        blocked = set(chapter_used_voices) | set(exclude_ids)

        def accepts(candidate: _VoiceInfo | None, *, allow_legacy: bool) -> bool:
            if not self._voice_is_acceptable(
                voices,
                candidate,
                gender=gender,
                is_system_character=is_system_character,
                narrator_id=narrator_id,
                allow_legacy=allow_legacy,
            ):
                return False
            if candidate.voice_id not in blocked:
                return True
            return self._chapter_pool_exhausted(
                voices,
                gender=gender,
                is_system_character=is_system_character,
                narrator_id=narrator_id,
                blocked=blocked,
            )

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
            if accepts(existing, allow_legacy=True):
                # A voice already bound to this character outranks any new
                # Stage A preselection, otherwise stable roles would jump
                # voices on every chapter.
                return existing  # type: ignore[return-value]

        if preselected_voice_id:
            chosen = _voice_by_id(voices, preselected_voice_id)
            if accepts(chosen, allow_legacy=False):
                return chosen  # type: ignore[return-value]

        for suggestion in (_as_str(suggested_voice_id), _as_str(span.voice_id)):
            if not suggestion:
                continue
            voice = _voice_by_id(voices, suggestion)
            if accepts(voice, allow_legacy=False):
                return voice  # type: ignore[return-value]

        picked = self._pick_voice(
            voices,
            gender=gender,
            age_group=age_group,
            persona=persona,
            used_counts=used_counts,
            narrator_id=narrator_id,
            exclude_ids=exclude_ids,
            chapter_used_voices=chapter_used_voices,
            is_system_character=is_system_character,
            persona_tags=persona_tags,
            timbre_tags=timbre_tags,
            chapter_genre=getattr(self, "_chapter_genre", ""),
            remote_voices=remote_voices,
        )
        if picked.voice_id:
            return picked

        default_id = self._default_character_voice(defaults, gender, age_group)
        if default_id:
            voice = _voice_by_id(voices, default_id)
            if accepts(voice, allow_legacy=False):
                return voice  # type: ignore[return-value]
            if not voices:
                return _VoiceInfo(
                    voice_id=default_id,
                    name=default_id,
                    gender=gender,
                    age_group=age_group,
                )
        return picked

    def _voice_profile_score(
        self,
        voice: _VoiceInfo,
        *,
        age_group: str,
        persona: str,
        persona_tags: Sequence[str] = (),
        elder_fallback: bool = False,
        allow_dialect: bool = False,
        child_fallback: bool = False,
        timbre_tags: Sequence[str] = (),
        chapter_genre: str = "",
    ) -> int:
        """Score how well a voice matches the character profile.

        The score deliberately excludes the per-chapter mutex penalty and the
        self-occupancy penalty so callers (early recast comparison) can use it
        as a stable portrait-match value.  Old free-form ``tags`` (those that
        legacy inference did not promote into ``persona_tags``) keep the V2
        +14/+42 weighting for backwards compatibility.
        """
        legacy_tags_only = not (
            voice.persona_tags
            or voice.timbre_tags
            or _as_str_list(timbre_tags)
            or _as_str(chapter_genre)
        )
        value, _reasons = _score_voice_dimensions(
            voice,
            age_group=age_group,
            persona=persona,
            persona_tags=persona_tags,
            timbre_tags=timbre_tags,
            chapter_genre=chapter_genre,
            elder_fallback=elder_fallback,
            allow_dialect=allow_dialect,
            persona_tag_weight=14 if legacy_tags_only else _PERSONA_TAG_WEIGHT,
            persona_tag_cap=42 if legacy_tags_only else _PERSONA_TAG_CAP,
        )
        del child_fallback  # adjacent-age scoring covers the old fallback
        return value

    def _rank_pick_candidates(
        self,
        voices: Sequence[_VoiceInfo],
        *,
        gender: str,
        age_group: str,
        persona: str,
        used_counts: Mapping[str, int],
        narrator_id: str,
        exclude_ids: Collection[str],
        chapter_used_voices: Collection[str],
        is_system_character: bool,
        persona_tags: Sequence[str],
        timbre_tags: Sequence[str],
        chapter_genre: str,
    ) -> list[ScoredVoiceCandidate]:
        if not voices:
            return []
        pool = self._candidate_pool(
            voices,
            gender=gender,
            is_system_character=is_system_character,
            narrator_id=narrator_id,
        )
        if not pool:
            return []
        blocked = set(exclude_ids) | set(chapter_used_voices)
        elder_fallback = False
        if age_group == "elder":
            elder = [voice for voice in pool if voice.age_group == "elder"]
            if elder:
                if all(voice.voice_id in blocked for voice in elder):
                    # Every same-gender elder voice is already cast in this
                    # chapter: fall back to a mature adult voice instead of
                    # duplicating an elder.
                    elder_fallback = True
                else:
                    pool = elder
        return rank_voices_for_character(
            pool,
            gender=gender,
            age_group=age_group,
            persona=persona,
            persona_tags=tuple(_as_str_list(persona_tags)),
            timbre_tags=tuple(_as_str_list(timbre_tags)),
            chapter_genre=chapter_genre,
            narrator_id=narrator_id,
            exclude_ids=exclude_ids,
            chapter_used_voices=chapter_used_voices,
            used_counts=used_counts,
            is_system_character=is_system_character,
            elder_fallback=elder_fallback,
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
        exclude_ids: Collection[str] = (),
        chapter_used_voices: Collection[str] = (),
        is_system_character: bool = False,
        persona_tags: Sequence[str] = (),
        timbre_tags: Sequence[str] = (),
        chapter_genre: str = "",
        remote_voices: Sequence[_VoiceInfo] = (),
    ) -> _VoiceInfo:
        empty = _VoiceInfo(voice_id="", name="", gender=gender, age_group=age_group)
        if not voices and not remote_voices:
            return empty
        rank_kwargs = dict(
            gender=gender,
            age_group=age_group,
            persona=persona,
            used_counts=used_counts,
            narrator_id=narrator_id,
            exclude_ids=exclude_ids,
            chapter_used_voices=chapter_used_voices,
            is_system_character=is_system_character,
            persona_tags=persona_tags,
            timbre_tags=timbre_tags,
            chapter_genre=chapter_genre,
        )
        local_ranked = self._rank_pick_candidates(voices, **rank_kwargs)
        blocked = set(exclude_ids) | set(chapter_used_voices)

        if not remote_voices:
            if not local_ranked:
                return empty
            chosen = local_ranked[0]
            if chosen.voice_id in blocked:
                logger.warning(
                    "Same-chapter voice pool exhausted for gender=%s age=%s; "
                    "reusing %s",
                    gender,
                    age_group,
                    chosen.voice_id,
                )
            return chosen.voice

        # On-demand casting: local voices are always tried first.  A registry
        # voice is only adopted when the local best is missing / too weak, or
        # when the online candidate is clearly more fitting.
        remote_ranked = self._rank_pick_candidates(remote_voices, **rank_kwargs)
        local_best = next(
            (cand for cand in local_ranked if not cand.occupied_by), None
        )
        remote_best = next(
            (cand for cand in remote_ranked if not cand.occupied_by), None
        )
        min_local_score = int(
            getattr(self.config, "registry_fallback_min_local_score", 20)
        )
        score_margin = int(
            getattr(self.config, "registry_fallback_score_margin", 12)
        )

        chosen: ScoredVoiceCandidate | None = None
        if local_best is not None and local_best.score >= min_local_score:
            if (
                remote_best is not None
                and remote_best.score - local_best.score >= score_margin
            ):
                chosen = remote_best
            else:
                chosen = local_best
        elif remote_best is not None:
            chosen = remote_best
        elif remote_ranked:
            # Every online candidate is already taken this chapter: degrade to
            # the regular best-effort reuse instead of failing the role.
            chosen = remote_ranked[0]
        elif local_ranked:
            chosen = local_ranked[0]
        if chosen is None:
            return empty
        if chosen.voice_id in blocked:
            logger.warning(
                "Same-chapter voice pool exhausted for gender=%s age=%s; "
                "reusing %s",
                gender,
                age_group,
                chosen.voice_id,
            )
        return chosen.voice

    def _route_generic_voice(
        self,
        voices: Sequence[_VoiceInfo],
        defaults: Mapping[str, Any],
        gender: str,
        age_group: str,
        used_counts: Mapping[str, int],
        narrator_id: str,
        *,
        exclude_ids: Collection[str] = (),
        chapter_used_voices: Collection[str] = (),
        remote_voices: Sequence[_VoiceInfo] = (),
    ) -> _VoiceInfo:
        blocked = set(exclude_ids) | set(chapter_used_voices)
        default_id = self._default_character_voice(defaults, gender, age_group)
        if default_id and default_id not in blocked:
            voice = _voice_by_id(voices, default_id)
            if self._voice_is_acceptable(
                voices,
                voice,
                gender=gender,
                is_system_character=False,
                narrator_id=narrator_id,
            ):
                return voice  # type: ignore[return-value]
        return self._pick_voice(
            voices,
            gender=gender,
            age_group=age_group,
            persona="",
            used_counts=used_counts,
            narrator_id=narrator_id,
            exclude_ids=exclude_ids,
            chapter_used_voices=chapter_used_voices,
            remote_voices=remote_voices,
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
        remote_voices: Sequence[_VoiceInfo] = (),
    ) -> None:
        # Snapshot the pre-chapter state before Stage A merges can touch the
        # entries.  Early persona recasts are only allowed for characters that
        # started this chapter with no persona, few lines and no stabilization.
        original_states: dict[str, tuple[int, str, bool]] = dict(
            getattr(self, "_chapter_original_cast_state", {}) or {}
        )
        if not original_states:
            original_states = {
                entry.name.casefold(): (
                    entry.lineCount,
                    (entry.persona or "").strip(),
                    bool(entry.castStabilized),
                )
                for entry in cast
            }
        narrator = self._resolve_narrator(
            voices,
            defaults,
            narrator_voice_id,
            narrator_voice_name,
            remote_voices=remote_voices,
        )
        self._chapter_genre = _normalize_genre(
            getattr(self, "_last_llm_chapter_genre", ""),
            getattr(self, "_chapter_style_preset", "default"),
        )
        stage_a_table = dict(getattr(self, "_stage_a_table", {}) or {})
        stage_a_by_fold = {
            name.casefold(): character for name, character in stage_a_table.items()
        }
        reserved_stage_voices = {
            character.voice_id
            for character in stage_a_table.values()
            if character.voice_id
        }
        alias_map = getattr(self, "_chapter_alias_map", {}) or {}

        # Stage A formal characters stay in the persistent cast.  Ephemeral
        # walk-on roles are only resolved through a temporary entry below.
        for character in stage_a_table.values():
            if character.ephemeral:
                continue
            entry_index = _find_cast_index(cast, character.name)
            if entry_index < 0:
                cast.append(
                    CastEntry(
                        name=character.name,
                        gender=character.gender
                        if character.gender in {"M", "F"}
                        else "U",
                        ageGroup=character.age_group or "adult",
                        persona=character.persona,
                        personaTags=list(character.persona_tags),
                        timbreTags=list(character.timbre_tags),
                        aliases=list(character.aliases),
                        lineCount=0,
                        lastSeenChapterIndex=chapter_index,
                    )
                )
                continue
            entry = cast[entry_index]
            if entry.gender not in {"M", "F"} and character.gender in {"M", "F"}:
                entry.gender = character.gender
            if (
                character.age_group in {"child", "youth", "middle", "elder"}
                and (entry.ageGroup or "") in {"", "adult"}
            ):
                entry.ageGroup = character.age_group
            if not entry.persona and character.persona:
                entry.persona = character.persona
            if character.persona_tags:
                entry.personaTags = _merge_unique_tags(
                    entry.personaTags, character.persona_tags
                )
            if character.timbre_tags:
                entry.timbreTags = _merge_unique_tags(
                    entry.timbreTags, character.timbre_tags
                )
            for alias in character.aliases:
                if alias and alias.casefold() != entry.name.casefold() and all(
                    alias.casefold() != existing.casefold()
                    for existing in entry.aliases
                ):
                    entry.aliases.append(alias)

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

        # Voices already fixed for this chapter (user locks) are reserved up
        # front; every character resolved later joins this set as well.
        chapter_used_voices: set[str] = {
            entry.voice_id
            for entry in cast
            if entry.lockedByUser and entry.voice_id
        }

        # A lock pointing at an upstream-invalid voice id (for example one
        # imported from a stale cloud catalogue) is downgraded instead of
        # being propagated or raising.
        for entry in cast:
            if not entry.lockedByUser or not voices:
                continue
            if _voice_by_id(voices, entry.voice_id) is not None:
                continue
            entry.lockedByUser = False
            chapter_used_voices.discard(entry.voice_id)
            entry.voice_id = ""
            entry.voiceName = ""
            fallback = self._pick_voice(
                voices,
                gender=entry.gender if entry.gender in {"M", "F"} else "U",
                age_group=entry.ageGroup or "adult",
                persona=entry.persona,
                used_counts=used_counts,
                narrator_id=narrator.voice_id,
                exclude_ids=reserved_stage_voices,
                chapter_used_voices=chapter_used_voices,
                is_system_character=_is_system_ai_character(
                    entry.name,
                    entry.persona,
                    _merge_unique_tags(
                        entry.personaTags, _attr(entry, "tags", default=[])
                    ),
                ),
                persona_tags=tuple(
                    _merge_unique_tags(
                        entry.personaTags, _attr(entry, "tags", default=[])
                    )
                ),
                timbre_tags=tuple(_as_str_list(entry.timbreTags)),
                chapter_genre=getattr(self, "_chapter_genre", ""),
                remote_voices=remote_voices,
            )
            if fallback.voice_id:
                entry.voice_id = fallback.voice_id
                entry.voiceName = fallback.name
                chapter_used_voices.add(fallback.voice_id)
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
        def pass2_order(
            item: tuple[str, list[tuple[int, DirectedSpan]]],
        ) -> tuple[int, int]:
            key, members = item
            entry_index = _find_cast_index(cast, key)
            entry = cast[entry_index] if entry_index >= 0 else None
            stage_character = stage_a_by_fold.get(key.casefold())
            if entry is not None and entry.lockedByUser:
                rank = 0
            elif (
                entry is not None
                and entry.voice_id
                and _voice_by_id(voices, entry.voice_id) is not None
            ):
                rank = 1
            elif (
                (stage_character is not None and stage_character.ephemeral)
                or any(
                    getattr(member_span, "is_ephemeral_speaker", False)
                    for _idx, member_span in members
                )
                or _is_generic_minor_name(key)
            ):
                rank = 3
            else:
                rank = 2
            return (rank, -len(members))

        resolved: dict[str, tuple[CastEntry, _VoiceInfo]] = {}
        for key, members in sorted(grouped.items(), key=pass2_order):
            chapter_age = _vote_chapter_age(members, self._llm_dialogue_indices)
            chapter_persona = _vote_chapter_persona(members)
            suggested_voice_id = _vote_suggested_voice(
                members, voices, narrator.voice_id
            )
            stage_character = stage_a_by_fold.get(key.casefold())

            # Weighted gender votes for this chapter: strong Stage A evidence
            # (+3), ordinary Stage A cards (+2), Stage B LLM dialogue (+2) and
            # rule-layer dialogue (+1).
            chapter_votes = {"M": 0, "F": 0}
            stage_a_strong_gender = ""
            if (
                stage_character is not None
                and stage_character.gender in {"M", "F"}
            ):
                if (
                    _normalize_confidence_level(
                        stage_character.gender_confidence
                    )
                    == "high"
                    and bool(_as_str(stage_character.gender_evidence))
                ):
                    chapter_votes[stage_character.gender] += 3
                    stage_a_strong_gender = stage_character.gender
                else:
                    chapter_votes[stage_character.gender] += 2
            for member_index, member_span in members:
                member_gender = _normalize_gender(member_span.gender)
                if member_gender in {"M", "F"}:
                    chapter_votes[member_gender] += (
                        2
                        if member_index in self._llm_dialogue_indices
                        else 1
                    )
            if chapter_votes["M"] > chapter_votes["F"]:
                chapter_gender = "M"
            elif chapter_votes["F"] > chapter_votes["M"]:
                chapter_gender = "F"
            else:
                chapter_gender = "U"

            entry_index = _find_cast_index(cast, key)
            if entry_index < 0:
                stage_age_group = (
                    stage_character.age_group if stage_character is not None else ""
                )
                if (
                    chapter_age == "adult"
                    and stage_age_group in {"child", "youth", "middle", "elder"}
                ):
                    # A generic "adult" chapter vote must not erase the more
                    # specific age extracted by Stage A.
                    new_age_group = stage_age_group
                else:
                    new_age_group = chapter_age or stage_age_group or "adult"
                new_entry = CastEntry(
                    name=key,
                    gender=chapter_gender
                    if chapter_gender in {"M", "F"}
                    else (
                        stage_character.gender
                        if stage_character is not None
                        and stage_character.gender in {"M", "F"}
                        else "U"
                    ),
                    ageGroup=new_age_group,
                    persona=chapter_persona
                    or (
                        stage_character.persona
                        if stage_character is not None
                        else ""
                    ),
                    personaTags=list(stage_character.persona_tags)
                    if stage_character is not None
                    else [],
                    timbreTags=list(stage_character.timbre_tags)
                    if stage_character is not None
                    else [],
                    aliases=list(stage_character.aliases)
                    if stage_character is not None
                    else [],
                    lineCount=0,
                    lastSeenChapterIndex=chapter_index,
                )
                is_ephemeral = (
                    (stage_character is not None and stage_character.ephemeral)
                    or any(
                        getattr(member_span, "is_ephemeral_speaker", False)
                        for _idx, member_span in members
                    )
                    or _is_generic_minor_name(key)
                )
                if is_ephemeral:
                    entry = new_entry
                else:
                    cast.append(new_entry)
                    entry_index = len(cast) - 1
                    entry = new_entry
            else:
                entry = cast[entry_index]

            (
                original_line_count,
                original_persona,
                original_stabilized,
            ) = original_states.get(
                (entry.name or key).casefold(),
                (
                    entry.lineCount,
                    (entry.persona or "").strip(),
                    bool(entry.castStabilized),
                ),
            )

            current_votes = (
                entry.genderVotes
                if isinstance(entry.genderVotes, Mapping)
                else {}
            )
            entry_votes = {
                "M": _coerce_vote_int(current_votes.get("M")),
                "F": _coerce_vote_int(current_votes.get("F")),
            }
            for side in ("M", "F"):
                entry_votes[side] += chapter_votes[side]
            entry.genderVotes = entry_votes

            if entry.gender not in {"M", "F"}:
                if entry_votes["M"] > entry_votes["F"]:
                    entry.gender = "M"
                elif entry_votes["F"] > entry_votes["M"]:
                    entry.gender = "F"
                elif (
                    stage_character is not None
                    and stage_character.gender in {"M", "F"}
                ):
                    entry.gender = stage_character.gender

            gender_flipped = False
            if entry.gender in {"M", "F"} and not entry.lockedByUser:
                current_gender = entry.gender
                opposite_gender = "F" if current_gender == "M" else "M"
                strong_opposite = (
                    stage_a_strong_gender == opposite_gender
                    and chapter_votes[current_gender] == 0
                )
                if (
                    entry_votes[opposite_gender]
                    >= entry_votes[current_gender] + 2
                    or strong_opposite
                ):
                    # The cumulative weighted votes now favour the opposite
                    # gender: flip and drop the mismatched voice so the
                    # character is recast below.
                    entry.gender = opposite_gender
                    previous_voice_id = entry.voice_id
                    entry.voice_id = ""
                    entry.voiceName = ""
                    if previous_voice_id:
                        remaining = used_counts.get(previous_voice_id, 0) - 1
                        if remaining > 0:
                            used_counts[previous_voice_id] = remaining
                        else:
                            used_counts.pop(previous_voice_id, None)
                    entry.castStabilized = False
                    gender_flipped = True

            if entry.gender in {"M", "F"}:
                final_gender = entry.gender
                opposite_gender = "F" if final_gender == "M" else "M"
                lead = entry_votes[final_gender] - entry_votes[opposite_gender]
                llm_support = (
                    stage_character is not None
                    and stage_character.gender == final_gender
                ) or any(
                    member_index in self._llm_dialogue_indices
                    and _normalize_gender(member_span.gender) == final_gender
                    for member_index, member_span in members
                )
                if stage_a_strong_gender == final_gender or lead >= 4:
                    computed_confidence = "high"
                elif llm_support or lead >= 2:
                    computed_confidence = "medium"
                else:
                    computed_confidence = "low"
                if gender_flipped:
                    entry.genderConfidence = computed_confidence
                elif _CONFIDENCE_RANK[computed_confidence] > _CONFIDENCE_RANK[
                    _normalize_confidence_level(entry.genderConfidence)
                ]:
                    entry.genderConfidence = computed_confidence

            if chapter_age and (
                chapter_age != "adult" or (entry.ageGroup or "") in {"", "adult"}
            ):
                entry.ageGroup = chapter_age
            if chapter_persona:
                entry.persona = chapter_persona
            if stage_character is not None and stage_character.persona_tags:
                entry.personaTags = _merge_unique_tags(
                    entry.personaTags, stage_character.persona_tags
                )
            if stage_character is not None and stage_character.timbre_tags:
                entry.timbreTags = _merge_unique_tags(
                    entry.timbreTags, stage_character.timbre_tags
                )
            entry.lineCount += len(members)
            entry.lastSeenChapterIndex = max(
                entry.lastSeenChapterIndex, chapter_index
            )

            preselected_voice_id = (
                stage_character.voice_id if stage_character is not None else ""
            )
            exclude_ids = frozenset(reserved_stage_voices - {preselected_voice_id})

            existing_voice = _voice_by_id(voices, entry.voice_id)
            existing_voice_valid = bool(
                existing_voice is not None
                and self._voice_is_acceptable(
                    voices,
                    existing_voice,
                    gender=entry.gender
                    if entry.gender in {"M", "F"}
                    else "U",
                    is_system_character=_is_system_ai_character(
                        entry.name, entry.persona, entry.personaTags
                    ),
                    narrator_id=narrator.voice_id,
                    allow_legacy=True,
                )
            )

            voice = self._resolve_character_voice(
                entry,
                members[0][1],
                voices,
                defaults,
                used_counts,
                narrator.voice_id,
                suggested_voice_id=suggested_voice_id,
                preselected_voice_id=preselected_voice_id,
                exclude_ids=exclude_ids,
                chapter_used_voices=chapter_used_voices,
                remote_voices=remote_voices,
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
            if voice.voice_id:
                chapter_used_voices.add(voice.voice_id)

            # One-shot early persona recast: only for a still-unproven role
            # (no persona, <=2 lines, never stabilized) whose newly merged
            # persona tags clearly point at a better unused voice.
            if (
                not gender_flipped
                and not entry.lockedByUser
                and original_line_count <= 2
                and not original_persona
                and not original_stabilized
                and bool(entry.personaTags)
                and existing_voice_valid
                and existing_voice is not None
                and entry.voice_id == existing_voice.voice_id
            ):
                early_is_system = _is_system_ai_character(
                    entry.name, entry.persona, entry.personaTags
                )
                early_gender = (
                    entry.gender if entry.gender in {"M", "F"} else "U"
                )
                early_pool = self._candidate_pool(
                    voices,
                    gender=early_gender,
                    is_system_character=early_is_system,
                    narrator_id=narrator.voice_id,
                )
                early_blocked = set(chapter_used_voices) | set(exclude_ids)
                early_candidates = [
                    candidate
                    for candidate in early_pool
                    if candidate.voice_id not in early_blocked
                    and candidate.voice_id != existing_voice.voice_id
                ]
                if early_candidates:
                    early_age = entry.ageGroup or "adult"
                    early_dialect = (
                        "方言" in (entry.persona or "")
                        or "口音" in (entry.persona or "")
                    )
                    early_tags = tuple(entry.personaTags)

                    def early_score(candidate: _VoiceInfo) -> int:
                        return self._voice_profile_score(
                            candidate,
                            age_group=early_age,
                            persona=entry.persona,
                            persona_tags=early_tags,
                            allow_dialect=early_dialect,
                            timbre_tags=tuple(entry.timbreTags),
                            chapter_genre=getattr(self, "_chapter_genre", ""),
                        )

                    current_score = early_score(existing_voice)
                    best_candidate = max(
                        early_candidates,
                        key=lambda candidate: (
                            early_score(candidate),
                            -used_counts.get(candidate.voice_id, 0),
                        ),
                    )
                    if early_score(best_candidate) - current_score >= 25:
                        previous_voice_id = existing_voice.voice_id
                        remaining = (
                            used_counts.get(previous_voice_id, 0) - 1
                        )
                        if remaining > 0:
                            used_counts[previous_voice_id] = remaining
                        else:
                            used_counts.pop(previous_voice_id, None)
                        entry.voice_id = best_candidate.voice_id
                        entry.voiceName = best_candidate.name
                        used_counts[best_candidate.voice_id] = (
                            used_counts.get(best_candidate.voice_id, 0) + 1
                        )
                        chapter_used_voices.discard(previous_voice_id)
                        chapter_used_voices.add(best_candidate.voice_id)
                        entry.castStabilized = True
                        voice = best_candidate

            resolved_key = (entry.name or key).casefold()
            resolved[resolved_key] = (entry, voice)
            # ``ephemeral_entry`` never enters ``cast``; the chapter table
            # keeps the ephemeral marker for callers that need it.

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
                    exclude_ids=frozenset(
                        chapter_used_voices | reserved_stage_voices
                    ),
                    chapter_used_voices=chapter_used_voices,
                    remote_voices=remote_voices,
                )
                span.speaker = GENERIC_SPEAKER
                span.voice_id = voice.voice_id
                span.voice_name = voice.name
                used_counts[voice.voice_id] = used_counts.get(voice.voice_id, 0) + 1
                if voice.voice_id:
                    chapter_used_voices.add(voice.voice_id)
                continue

            known_index = _find_cast_index(cast, speaker)
            if known_index >= 0:
                resolved_key = cast[known_index].name.casefold()
            else:
                resolved_key = _canonical_speaker(speaker, alias_map).casefold()
            item = resolved.get(resolved_key)
            if item is None:  # pragma: no cover - defensive
                voice = self._route_generic_voice(
                    voices,
                    defaults,
                    span.gender or "U",
                    span.age_group or "adult",
                    used_counts,
                    narrator.voice_id,
                    exclude_ids=frozenset(
                        chapter_used_voices | reserved_stage_voices
                    ),
                    chapter_used_voices=chapter_used_voices,
                    remote_voices=remote_voices,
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
        paragraphs: Sequence[str] | None = None,
        narrator_voice_id: str = "",
        narrator_voice_name: str = "",
        defaults: Mapping[str, Any] | None = None,
        remote_voices: Sequence[_VoiceInfo] = (),
    ) -> None:
        self._llm_success_windows = 0
        self._llm_total_windows = 0
        self._llm_truncated_responses = 0
        self._llm_prompt_mode = _LLM_STAGE_B
        windows = self._build_llm_windows(spans)
        if not windows:
            return
        narrator = self._resolve_narrator(
            voices,
            defaults or {},
            narrator_voice_id,
            narrator_voice_name,
            remote_voices=remote_voices,
        )

        timeout_sec = float(getattr(self.config, "llm_timeout_sec", 75.0) or 75.0)

        async def run_llm_phase() -> dict[int, dict[str, Any]]:
            await self._maybe_run_stage_a(
                spans,
                cast,
                voices,
                body_text=body_text,
                chapter_index=chapter_index,
                narrator_id=narrator.voice_id,
            )
            self._chapter_casting_prompt = self._build_chapter_casting_prompt()

            known_characters = [
                _format_known_character(entry)
                for entry in _select_active_cast(cast, chapter_index, body_text)
            ]
            # Second funnel layer: once Stage A has produced a fixed chapter
            # casting table, Stage B no longer needs the full voice roster.
            if self._chapter_casting_prompt:
                roster = ""
            else:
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

            async def run_windows() -> dict[int, dict[str, Any]]:
                truncated_before = self._llm_truncated_responses
                results = await asyncio.gather(
                    *(
                        self._call_llm(w_text, known_characters, roster)
                        for w_text in window_texts
                    ),
                    return_exceptions=True,
                )
                collected: dict[int, dict[str, Any]] = {}
                window_quote_indices: set[int] = set()
                failed_windows = 0
                for (_lines, window_indices), result in zip(windows, results):
                    if isinstance(result, BaseException):
                        failed_windows += 1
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
                            else item.get(
                                "n", item.get("index", item.get("quote"))
                            )
                        )
                        if (
                            quote_index is None
                            or quote_index not in allowed_indices
                            or not (0 <= quote_index < len(spans))
                        ):
                            continue
                        collected[quote_index] = dict(item)
                    for quote_index in window_indices:
                        if (
                            0 <= quote_index < len(spans)
                            and spans[quote_index].is_dialogue
                        ):
                            window_quote_indices.add(quote_index)
                missing_q = sorted(
                    index
                    for index in window_quote_indices
                    if index not in collected
                )
                truncated = (
                    self._llm_truncated_responses > truncated_before
                )
                # A fully complete ``[]`` answer means "nothing to attribute";
                # only recover gaps when the payload was cut off, a window
                # failed, or Stage B already produced usable attributions.
                if (
                    1 <= len(missing_q) <= _GAP_FILL_LIMIT
                    and (truncated or failed_windows or collected)
                ):
                    collected.update(
                        await self._gap_fill_attributions(
                            spans,
                            missing_q,
                            paragraphs=paragraphs,
                            known_characters=known_characters,
                            roster=roster,
                        )
                    )
                return collected

            return await run_windows()

        if self._http_client is None:
            async with httpx.AsyncClient(
                trust_env=False, timeout=timeout_sec
            ) as batch_client:
                self._batch_http_client = batch_client
                try:
                    attributions = await run_llm_phase()
                finally:
                    self._batch_http_client = None
        else:
            attributions = await run_llm_phase()

        self._apply_llm_attributions(spans, attributions)
        self._llm_dialogue_indices = {
            index
            for index in attributions
            if 0 <= index < len(spans) and spans[index].is_dialogue
        }

    def _casting_funnel_voice_count(
        self, voices: Sequence[_VoiceInfo], narrator_id: str = ""
    ) -> int:
        narrator = _as_str(narrator_id).strip()
        count = 0
        for index, raw in enumerate(voices):
            voice = _coerce_scoring_voice(raw, index)
            if voice is None:
                continue
            if not voice.voice_id or voice.voice_id == narrator:
                continue
            if _is_narrator_voice(voice) or _is_system_ai_voice(voice):
                continue
            count += 1
        return count

    def _casting_funnel_enabled(
        self, voices: Sequence[_VoiceInfo], narrator_id: str = ""
    ) -> bool:
        threshold = int(
            getattr(self.config, "casting_funnel_threshold", 40) or 40
        )
        return (
            self._casting_funnel_voice_count(voices, narrator_id) > threshold
        )

    async def _maybe_run_stage_a(
        self,
        spans: Sequence[DirectedSpan],
        cast: Sequence[CastEntry],
        voices: Sequence[_VoiceInfo],
        *,
        body_text: str,
        chapter_index: int,
        narrator_id: str,
    ) -> bool:
        """Extract full-chapter character cards before per-window Stage B.

        Any failure is logged and swallowed so the single-stage Stage B path
        (never ``rule_only``) still runs.
        """
        dialogue_count = sum(1 for span in spans if span.is_dialogue)
        if dialogue_count < 2:
            return False
        batches = _split_stage_a_batches(body_text)
        if not batches:
            return False

        normalized_voices: list[_VoiceInfo] = []
        for voice_index, raw_voice in enumerate(voices):
            voice_info = _coerce_scoring_voice(raw_voice, voice_index)
            if voice_info is not None:
                normalized_voices.append(voice_info)
        voices = normalized_voices

        known_characters: list[str] = []
        for entry in _select_active_cast(cast, chapter_index, body_text):
            if entry.name == GENERIC_SPEAKER:
                continue
            if sanitize_character_name(entry.name) is None:
                continue
            known_characters.append(_format_known_character(entry))
        if self._casting_funnel_enabled(voices, narrator_id):
            # First funnel layer: do not inject the full voice roster; Stage A
            # only extracts the character profile and chapter genre.
            roster = ""
        else:
            roster = self._build_casting_roster(
                voices,
                narrator_id=narrator_id,
                cast=cast,
                limit_per_gender=None,
                max_desc_chars=None,
            )

        cards: list[_StageACharacter] = []
        previous_mode = getattr(self, "_llm_prompt_mode", _LLM_STAGE_B)
        for batch in batches:
            self._llm_prompt_mode = _LLM_STAGE_A
            try:
                raw_cards = await self._call_llm(
                    batch, known_characters, roster
                )
            except Exception as exc:
                logger.warning(
                    "Stage A character extraction failed for chapter %s: %s",
                    chapter_index,
                    exc,
                )
                return False
            finally:
                self._llm_prompt_mode = previous_mode
            if not raw_cards:
                continue
            for raw in raw_cards:
                card = _coerce_stage_a_card(raw)
                if card is not None:
                    cards.append(card)

        self._chapter_genre = _normalize_genre(
            getattr(self, "_last_llm_chapter_genre", ""),
            getattr(self, "_chapter_style_preset", "default"),
        )

        if not cards:
            logger.warning(
                "Stage A returned no usable characters for chapter %s; "
                "continuing with single-stage Stage B",
                chapter_index,
            )
            return False

        merged = _merge_stage_a_cards(cards)
        self._merge_stage_a_with_cast(cast, merged, voices, chapter_index)
        self._preselect_stage_a_voices(merged, cast, voices, narrator_id)
        self._stage_a_table = {card.name: card for card in merged}
        self._chapter_alias_map = self._build_chapter_alias_map(cast, merged)
        return True

    def _merge_stage_a_with_cast(
        self,
        cast: list[CastEntry],
        cards: Sequence[_StageACharacter],
        voices: Sequence[_VoiceInfo],
        chapter_index: int,
    ) -> None:
        """Merge Stage A names/aliases with historical split cast entries."""
        valid_voice_ids = {voice.voice_id for voice in voices if voice.voice_id}
        voice_names = {voice.voice_id: voice.name for voice in voices}

        for card in cards:
            names = {card.name, *card.aliases}
            indexes = [
                index
                for index, entry in enumerate(cast)
                if _entry_matches_names(entry, names)
            ]
            if not indexes:
                if card.ephemeral:
                    continue
                cast.append(
                    CastEntry(
                        name=card.name,
                        gender=card.gender
                        if card.gender in {"M", "F"}
                        else "U",
                        ageGroup=card.age_group or "adult",
                        persona=card.persona,
                        personaTags=list(card.persona_tags),
                        timbreTags=list(card.timbre_tags),
                        aliases=list(card.aliases),
                        lineCount=0,
                        lastSeenChapterIndex=chapter_index,
                    )
                )
                continue

            primary_index = next(
                (
                    index
                    for index in indexes
                    if cast[index].name == card.name
                ),
                None,
            )
            if primary_index is None:
                primary_index = max(
                    indexes,
                    key=lambda index: (
                        cast[index].lockedByUser,
                        cast[index].lineCount,
                    ),
                )
            entries = [cast[index] for index in indexes]
            merged = cast[primary_index].model_copy(deep=True)

            aliases: list[str] = []
            seen_aliases = {card.name.casefold()}
            for entry in entries:
                for raw_name in (entry.name, *entry.aliases):
                    clean = (raw_name or "").strip()
                    if not clean or clean.casefold() in seen_aliases:
                        continue
                    seen_aliases.add(clean.casefold())
                    aliases.append(clean)
            for raw_name in card.aliases:
                clean = (raw_name or "").strip()
                if not clean or clean.casefold() in seen_aliases:
                    continue
                seen_aliases.add(clean.casefold())
                aliases.append(clean)

            chosen_voice_id = ""
            for entry in sorted(
                entries,
                key=lambda item: (item.lockedByUser, item.lineCount),
                reverse=True,
            ):
                if not entry.voice_id:
                    continue
                if valid_voice_ids and entry.voice_id not in valid_voice_ids:
                    continue
                chosen_voice_id = entry.voice_id
                break
            if not chosen_voice_id and not valid_voice_ids:
                chosen_voice_id = merged.voice_id
            chosen_voice_name = ""
            if chosen_voice_id:
                chosen_voice_name = voice_names.get(chosen_voice_id, "")
                if not chosen_voice_name:
                    chosen_voice_name = next(
                        (
                            entry.voiceName
                            for entry in entries
                            if entry.voice_id == chosen_voice_id
                            and entry.voiceName
                        ),
                        "",
                    )

            # Preserve an already-established gender on existing cast entries;
            # let _resolve_all's weighted voting and strong-evidence flip logic
            # (with lockedByUser protection) decide whether to flip it.
            existing_gender = merged.gender if merged.gender in {"M", "F"} else next(
                (entry.gender for entry in entries if entry.gender in {"M", "F"}),
                "U",
            )
            gender = (
                existing_gender
                if existing_gender in {"M", "F"}
                else (card.gender if card.gender in {"M", "F"} else "U")
            )
            age_group = card.age_group or merged.ageGroup or "adult"
            persona = card.persona or merged.persona
            if not persona:
                persona = next(
                    (entry.persona for entry in entries if entry.persona), ""
                )

            merged.name = card.name
            merged.aliases = aliases
            merged.gender = gender
            merged.ageGroup = age_group
            merged.persona = persona
            if card.persona_tags:
                merged.personaTags = _merge_unique_tags(
                    merged.personaTags, card.persona_tags
                )
            if card.timbre_tags:
                merged.timbreTags = _merge_unique_tags(
                    merged.timbreTags, card.timbre_tags
                )
            merged.lineCount = sum(entry.lineCount for entry in entries)
            merged.lockedByUser = any(entry.lockedByUser for entry in entries)
            merged.lastSeenChapterIndex = max(
                entry.lastSeenChapterIndex for entry in entries
            )
            merged.voice_id = chosen_voice_id
            merged.voiceName = chosen_voice_name
            cast[primary_index] = merged
            for index in sorted(indexes, reverse=True):
                if index != primary_index:
                    folded_name = (cast[index].name or "").strip()
                    if folded_name and folded_name != card.name:
                        self.last_alias_merges.append((card.name, folded_name))
                    del cast[index]
            if primary_name := (entries[indexes.index(primary_index)].name or "").strip():
                if primary_name != card.name:
                    self.last_alias_merges.append((card.name, primary_name))

    def _preselect_stage_a_voices(
        self,
        cards: Sequence[_StageACharacter],
        cast: Sequence[CastEntry],
        voices: Sequence[_VoiceInfo],
        narrator_id: str,
    ) -> None:
        """Bind each Stage A character to a chapter-unique voice right away."""
        valid_voice_ids = {voice.voice_id for voice in voices if voice.voice_id}
        used_counts: dict[str, int] = {}
        for entry in cast:
            if entry.voice_id:
                used_counts[entry.voice_id] = (
                    used_counts.get(entry.voice_id, 0) + 1
                )
        used: set[str] = {narrator_id} if narrator_id else set()
        used.update(
            entry.voice_id
            for entry in cast
            if entry.lockedByUser and entry.voice_id
        )

        def card_order(card: _StageACharacter) -> int:
            entry_index = _find_cast_index(cast, card.name)
            if entry_index >= 0 and cast[entry_index].lockedByUser:
                return 0
            if (
                entry_index >= 0
                and cast[entry_index].voice_id in valid_voice_ids
            ):
                return 1
            if card.ephemeral or _is_generic_minor_name(card.name):
                return 3
            return 2

        for card in sorted(cards, key=card_order):
            chosen = ""
            entry_index = _find_cast_index(cast, card.name)
            is_system_character = _is_system_ai_character(
                card.name, card.persona, card.persona_tags
            )

            def accepts(candidate: _VoiceInfo | None, *, allow_legacy: bool) -> bool:
                if not self._voice_is_acceptable(
                    voices,
                    candidate,
                    gender=card.gender,
                    is_system_character=is_system_character,
                    narrator_id=narrator_id,
                    allow_legacy=allow_legacy,
                ):
                    return False
                if candidate.voice_id not in used:
                    return True
                return self._chapter_pool_exhausted(
                    voices,
                    gender=card.gender,
                    is_system_character=is_system_character,
                    narrator_id=narrator_id,
                    blocked=used,
                )

            if entry_index >= 0:
                existing = _voice_by_id(voices, cast[entry_index].voice_id)
                if accepts(existing, allow_legacy=True):
                    chosen = existing.voice_id  # type: ignore[union-attr]
            if not chosen and card.voice_id in valid_voice_ids:
                candidate = _voice_by_id(voices, card.voice_id)
                if accepts(candidate, allow_legacy=False):
                    chosen = candidate.voice_id  # type: ignore[union-attr]
            if not chosen:
                picked = self._pick_voice(
                    voices,
                    gender=card.gender,
                    age_group=card.age_group or "adult",
                    persona=card.persona,
                    used_counts=used_counts,
                    narrator_id=narrator_id,
                    exclude_ids=used,
                    chapter_used_voices=used,
                    is_system_character=is_system_character,
                    persona_tags=card.persona_tags,
                    timbre_tags=card.timbre_tags,
                    chapter_genre=getattr(self, "_chapter_genre", ""),
                )
                chosen = picked.voice_id
            card.voice_id = chosen
            if chosen:
                used.add(chosen)

    @staticmethod
    def _build_chapter_alias_map(
        cast: Sequence[CastEntry], cards: Sequence[_StageACharacter]
    ) -> dict[str, str]:
        alias_map: dict[str, str] = {}
        for card in cards:
            alias_map[card.name] = card.name
            for alias in card.aliases:
                alias_map[alias] = card.name
            entry_index = _find_cast_index(cast, card.name)
            if entry_index < 0:
                continue
            entry = cast[entry_index]
            alias_map.setdefault(entry.name, entry.name)
            for alias in entry.aliases:
                alias_map.setdefault(alias, entry.name)
        return alias_map

    def _build_chapter_casting_prompt(self) -> str:
        table = getattr(self, "_stage_a_table", {}) or {}
        if not table:
            return ""
        lines = [
            "【本章出场角色表（Stage A 已固化：标准名 + 别名 + 性别 + 已定音色）】"
        ]
        for card in table.values():
            aliases = "、".join(card.aliases) if card.aliases else "无"
            gender = _GENDER_LABELS.get(card.gender, "中性")
            age = _AGE_LABELS.get(card.age_group, card.age_group or "成年")
            voice = card.voice_id or "无可用音色"
            persona = card.persona or "无"
            kind = "龙套（本章临时）" if card.ephemeral else "正式角色"
            lines.append(
                f"- {card.name} | 别名：{aliases} | 性别：{gender} | "
                f"年龄：{age} | 音色：{voice} | 人设：{persona} | 类型：{kind}"
            )
        lines.append("对白归属必须复用上表标准名；不得把已定音色改配给其他角色。")
        return "\n".join(lines)

    def _build_gap_fill_text(
        self,
        spans: Sequence[DirectedSpan],
        missing_q: Sequence[int],
        *,
        paragraphs: Sequence[str] | None,
    ) -> str:
        lines = [
            "【补查任务：以下 [Q编号] 对白在初次归属中缺失，请只补充这些编号】"
        ]
        for quote_index in missing_q:
            span = spans[quote_index]
            lines.append(f"[Q{quote_index}] {span.text}")
            paragraph_index = span.paragraph_index
            if paragraphs:
                before = [
                    str(item).strip()
                    for item in paragraphs[
                        max(0, paragraph_index - 2) : paragraph_index
                    ]
                    if str(item).strip()
                ]
                after = [
                    str(item).strip()
                    for item in paragraphs[
                        paragraph_index + 1 : paragraph_index + 3
                    ]
                    if str(item).strip()
                ]
                if before:
                    lines.append("上文：" + " / ".join(before))
                if after:
                    lines.append("下文：" + " / ".join(after))
        lines.append(
            '请输出 JSON 对象 {"items":[{"q":编号,"is_dialogue":true,'
            '"speaker":"角色名","gender":"M/F/U","age":"child/youth/adult/middle/elder",'
            '"emotion":"","vocal":""}]}'
        )
        return "\n".join(lines)

    async def _gap_fill_attributions(
        self,
        spans: Sequence[DirectedSpan],
        missing_q: Sequence[int],
        *,
        paragraphs: Sequence[str] | None,
        known_characters: Sequence[str],
        roster: str,
    ) -> dict[int, dict[str, Any]]:
        result: dict[int, dict[str, Any]] = {}
        batches = [list(missing_q[:_GAP_FILL_BATCH])]
        if len(missing_q) > _GAP_FILL_BATCH:
            batches.append(list(missing_q[_GAP_FILL_BATCH:_GAP_FILL_LIMIT]))
        previous_mode = self._llm_prompt_mode
        self._llm_prompt_mode = _LLM_STAGE_B
        try:
            for batch in batches:
                if not batch:
                    continue
                text = self._build_gap_fill_text(
                    spans, batch, paragraphs=paragraphs
                )
                try:
                    items = await self._call_llm(
                        text, known_characters, roster
                    )
                except Exception as exc:
                    logger.warning(
                        "Gap-fill attribution request failed: %s", exc
                    )
                    continue
                allowed = set(batch)
                for item in items:
                    if not isinstance(item, Mapping):
                        continue
                    quote_index = _coerce_int(
                        item.get("q")
                        if item.get("q") is not None
                        else item.get("n", item.get("index", item.get("quote")))
                    )
                    if quote_index not in allowed:
                        continue
                    result[quote_index] = dict(item)
        finally:
            self._llm_prompt_mode = previous_mode
        return result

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
        self,
        spans: Sequence[DirectedSpan],
        max_chars: int = 2600,
        overlap: int = 500,
        max_quotes_per_window: int = 25,
    ) -> list[tuple[list[str], list[int]]]:
        windows: list[tuple[list[str], list[int]]] = []
        body_lines: list[str] = []
        body_indices: list[int] = []
        prefix_lines: list[str] = []
        total = 0
        quote_count = 0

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
            if body_lines and (
                total + len(line) + 1 > max_chars
                or (
                    span.is_dialogue
                    and quote_count >= max_quotes_per_window
                )
            ):
                windows.append((prefix_lines + body_lines, body_indices))
                prefix_lines = overlap_prefix(body_lines)
                body_lines = []
                body_indices = []
                total = 0
                quote_count = 0
            body_lines.append(line)
            body_indices.append(index)
            total += len(line) + 1
            if span.is_dialogue:
                quote_count += 1
        if body_lines:
            windows.append((prefix_lines + body_lines, body_indices))
        return windows

    def _build_casting_roster(
        self,
        voices: Sequence[_VoiceInfo],
        *,
        narrator_id: str = "",
        cast: Sequence[CastEntry] = (),
        limit_per_gender: int | None = 20,
        max_desc_chars: int | None = 100,
    ) -> str:
        if not voices:
            return ""
        pool = [
            voice
            for voice in voices
            if voice.voice_id != narrator_id and not _is_narrator_voice(voice)
        ]
        if _has_modern_char_voices(voices):
            # Legacy ``voc_*`` voices are only kept for characters that were
            # already bound to them; never offer them to the LLM for new roles.
            pool = [voice for voice in pool if not _is_legacy_voc_voice(voice)]
        # A symmetric "neutral" entry for a system voice would mislead the
        # LLM into casting it for ordinary unknown-gender characters.
        pool = [voice for voice in pool if not _is_system_ai_voice(voice)]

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
            if not _is_regional_dialect(voice.name, voice.description)
        ]
        candidates.sort(
            key=lambda voice: (
                0
                if _as_str(voice.voice_type, "personal").strip().lower()
                == "personal"
                else 1,
                voice.order,
            )
        )

        def pick(gender: str) -> list[_VoiceInfo]:
            group = [voice for voice in candidates if voice.gender == gender]
            ordered: list[_VoiceInfo] = []
            for personal_rank in (0, 1):
                bucket = [
                    voice
                    for voice in group
                    if (
                        0
                        if _as_str(voice.voice_type, "personal").strip().lower()
                        == "personal"
                        else 1
                    )
                    == personal_rank
                ]
                elders = [voice for voice in bucket if voice.age_group == "elder"][:2]
                others = [voice for voice in bucket if voice.age_group != "elder"]
                ordered.extend(elders + others)
            if limit_per_gender is None:
                return ordered
            return ordered[:limit_per_gender]

        neutral_limit = 2 if limit_per_gender is None else min(2, limit_per_gender)
        selected = pick("M") + pick("F") + [
            voice for voice in candidates if voice.gender == "U"
        ][:neutral_limit]
        seen: set[str] = set()
        lines: list[str] = []
        for voice in selected:
            if voice.voice_id in seen:
                continue
            seen.add(voice.voice_id)
            gender = {"M": "男", "F": "女"}.get(voice.gender, "中性")
            description = (voice.description or "").replace("\n", " ")
            if max_desc_chars is not None:
                description = description[:max_desc_chars]
            line = (
                f"- {voice.voice_id} | {gender} | {voice.age_group} | "
                f"{voice.name}：{description}"
            )
            if voice.tags:
                line += f" [标签: {'、'.join(voice.tags)}]"
            used_names = used_by_voice.get(voice.voice_id)
            if used_names:
                line += f" [已用: {'、'.join(used_names)}]"
            lines.append(line)
        return "\n".join(lines)

    def _build_stage_b_system_prompt(
        self,
        known_characters: Sequence[str],
        roster: str,
    ) -> str:
        system_prompt = (
            "你是有声书剧本导演与选角总监。\n"
            "[Q编号] 是角色对白：必须为正文窗内每条 [Q编号] 输出归属对象，"
            "q 严格对应 [Q编号] 原整数，禁止从 0 重编。\n"
            "[N编号] 是旁白，默认不要输出任何 [N编号] 条目。"
            "严禁为普通旁白添加 emotion 或 vocal；仅当旁白确有罕见的明显停顿"
            "或重大剧情转折时，才可选择性输出 "
            '{"n":编号,"emotion":"...","vocal":"...","pauseAfterMs":400}，'
            "且严禁修改旁白的 speaker 与 voice_id。\n"
            "若 [Q编号] 的内容其实是旁白、叙述或强调性引文而不是人物说话，"
            "必须输出 is_dialogue:false（或 isDialogue:false），不要臆造 speaker。\n"
            "若用户文本开头存在【上文衔接（只读，请勿为以下行输出编号）】或"
            "【前章末尾上下文（只读，请勿为以下行输出编号）】，这些内容仅作指代参考，"
            "禁止为只读区内容输出任何条目。\n"
            "为对白判断：q、is_dialogue(true/false)、speaker(角色名)、"
            "gender(严格 M/F/U)、age(child/youth/adult/middle/elder)、"
            "persona(15字内人设声线)、voice_id(从候选音色库中严格按性别选最贴合人设的"
            "voice_id)、emotion(15字内声学/发声指令，中性句必须为空 \"\")、"
            "emotion_level(仅限 \"none\" / \"mild\" / \"strong\")、"
            "vocal(仅限 \"\" / \"笑\" / \"叹气\" / \"咳嗽\" / \"清嗓子\")、"
            "pauseAfterMs(可选，80-1200 整数毫秒)。\n"
            "emotion_level 判定：\"none\" 用于中性陈述、信息交换、过渡句"
            "（emotion 必须为空 \"\"）；\"mild\" 用于调侃、反问、不屑、轻声提醒、"
            "无奈、急切、温和安抚、警惕试探等轻中度情绪；\"strong\" 用于暴怒、"
            "悲痛、惊恐、狂喜、嘲讽冷笑、哭腔、耳语压迫等强烈情绪或特殊发声。\n"
            "克制触发约束：不要给普通叙事推进的对白强行加戏，仅当语气有明确态度"
            "转折或情绪起伏时才给 mild；整章需要加情绪（mild + strong）的对白"
            "宜控制在有戏剧张力的关键句上，其余一律 none 且 emotion 留空。\n"
            "emotion 严禁输出抽象心理词（如“心情复杂”“内心波涛汹涌”"
            "“百感交集”），必须是 15 字以内、可直接听见的声学/发声指令，"
            "落到语速、音量、音调、气声等可听特征，例如“语速略快，带着急促质问”"
            "“压低嗓音，语调微冷带轻嗤”“语气轻快上扬，略带调侃”。\n"
            "新角色优先从候选音色库中未标注 [已用: ...] 的同性别音色中选择，"
            "严禁男选女或女选男；已知角色优先复用原名和已绑定的 voice_id。\n"
        )
        if known_characters:
            system_prompt += (
                "本书已知角色（优先复用原名和已绑定的 voice_id）："
                + "、".join(known_characters)
                + "\n"
            )
        if roster:
            system_prompt += "候选音色库：\n" + roster + "\n"
        chapter_casting_prompt = getattr(
            self, "_chapter_casting_prompt", ""
        ) or ""
        if chapter_casting_prompt:
            system_prompt += chapter_casting_prompt + "\n"
        system_prompt += (
            "严格输出 JSON 对象：{\"items\": [...]}，不要输出任何额外解释。"
            "示例（三条分别覆盖 none / mild / strong）：\n"
            '{"items":['
            '{"q":0,"is_dialogue":true,"speaker":"林凡","gender":"M",'
            '"age":"youth","persona":"沉稳青年男","voice_id":"voc_xxx",'
            '"emotion":"","emotion_level":"none","vocal":""},'
            '{"q":1,"is_dialogue":true,"speaker":"苏瑶","gender":"F",'
            '"age":"adult","persona":"清冷少女","voice_id":"voc_yyy",'
            '"emotion":"语气轻快上扬，略带调侃","emotion_level":"mild","vocal":""},'
            '{"q":2,"is_dialogue":true,"speaker":"苏瑶","gender":"F",'
            '"age":"adult","persona":"清冷少女","voice_id":"voc_yyy",'
            '"emotion":"压低嗓音，语调微冷带轻嗤","emotion_level":"strong",'
            '"vocal":""}]}'
        )
        return system_prompt

    def _build_stage_a_system_prompt(
        self,
        known_characters: Sequence[str],
        roster: str,
    ) -> str:
        system_prompt = (
            "你是中文有声书剧本导演。请通读全章正文，提取本章全部出场人物，"
            "并只输出 JSON 对象 {\"characters\": [...], \"chapter_genre\": \"古风\"}，"
            "不要输出额外解释。\n"
            "顶层可选字段 chapter_genre，仅限：古风/都市/悬疑/轻小说/科幻/历史/通用。\n"
            "每个角色字段：name(标准名)、aliases(别名数组)、"
            "gender(严格 M/F/U)、gender_confidence(0-1 浮点)、"
            "gender_evidence(必须引用正文依据，无依据留空)、"
            "age(child/youth/adult/middle/elder 五档)、"
            "persona(15字内人设声线)、persona_tags(2-4个气质词数组)、"
            "timbre_tags(1-3个声学质感词数组)、"
            "role_importance(lead/supporting/minor)、is_minor(布尔)"
        )
        if roster:
            system_prompt += "、voice_id(从候选音色库中按性别选择)"
        system_prompt += (
            "。\n"
            "同一角色的别名合并进 aliases，优先使用正文中最完整的标准名。\n"
            "泛指角色或戏份极少的龙套（例如 黑袍老者、店小二、粗豪大汉）"
            "必须标记 is_minor:true；性别必须有正文依据，无法判断时填 U。\n"
        )
        if known_characters:
            system_prompt += (
                "本书已知角色（优先复用标准名与别名）："
                + "、".join(known_characters)
                + "\n"
            )
        if roster:
            system_prompt += "候选音色库（完整非旁白列表）：\n" + roster + "\n"
        system_prompt += (
            "严格输出 JSON 对象：{\"characters\": [...]}。"
            "示例：{\"chapter_genre\":\"古风\",\"characters\":["
            "{\"name\":\"李青君\",\"aliases\":[\"青君\"],"
            "\"gender\":\"M\",\"gender_confidence\":0.9,"
            "\"gender_evidence\":\"他/少年\",\"age\":\"middle\","
            "\"persona\":\"清冷中年剑客\","
            "\"persona_tags\":[\"清冷\",\"沉稳\"],"
            "\"timbre_tags\":[\"低沉\",\"沙哑\"],"
            "\"role_importance\":\"lead\",\"is_minor\":false"
        )
        if roster:
            system_prompt += ",\"voice_id\":\"voc_xxx\""
        system_prompt += "}]}"
        return system_prompt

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

        mode = getattr(self, "_llm_prompt_mode", _LLM_STAGE_B)
        if mode == _LLM_STAGE_A:
            system_prompt = self._build_stage_a_system_prompt(
                known_characters, roster
            )
            max_tokens = 2048
        else:
            system_prompt = self._build_stage_b_system_prompt(
                known_characters, roster
            )
            max_tokens = 4096

        payload = {
            "model": _as_str(config.llm_model),
            "temperature": 0.1,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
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
                    if (
                        "response_format" in payload
                        and self._response_format_rejected(response)
                    ):
                        payload.pop("response_format", None)
                        logger.warning(
                            "LLM rejected response_format (status=%s); "
                            "retrying without it",
                            getattr(response, "status_code", "?"),
                        )
                        response = await client.post(
                            url, json=payload, headers=headers
                        )
                else:
                    async with httpx.AsyncClient(
                        trust_env=False, timeout=timeout_sec
                    ) as temp_client:
                        response = await temp_client.post(
                            url, json=payload, headers=headers
                        )
                        if (
                            "response_format" in payload
                            and self._response_format_rejected(response)
                        ):
                            payload.pop("response_format", None)
                            logger.warning(
                                "LLM rejected response_format (status=%s); "
                                "retrying without it",
                                getattr(response, "status_code", "?"),
                            )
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
            parsed, complete = self._parse_llm_response_with_meta(response)
            if not self._llm_response_retryable(response, parsed):
                if not complete:
                    self._llm_truncated_responses += 1
                return parsed
            if attempt >= max_retries:
                if not complete:
                    self._llm_truncated_responses += 1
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
    def _response_format_rejected(response: Any) -> bool:
        """Whether the upstream rejected the optional ``response_format``.

        OpenAI-compatible servers signal this with HTTP 400 or 422; we retry
        once without the parameter for either status.
        """
        try:
            status = int(getattr(response, "status_code", 200) or 200)
        except (TypeError, ValueError):
            return False
        return status in {400, 422}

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
        return self._parse_llm_response_with_meta(response)[0]

    def _parse_llm_response_with_meta(
        self, response: Any
    ) -> tuple[list[Any], bool]:
        try:
            status = int(getattr(response, "status_code", 200) or 200)
        except (TypeError, ValueError):
            status = 200
        if status >= 400:
            return [], True
        content = self._extract_llm_content(response)
        if content is None:
            return [], True
        cleaned = _strip_markdown_json(content)
        if cleaned:
            try:
                parsed_payload = json.loads(cleaned)
            except (TypeError, ValueError):
                parsed_payload = None
            if isinstance(parsed_payload, Mapping):
                for genre_key in ("chapter_genre", "chapterGenre", "genre"):
                    if genre_key in parsed_payload:
                        genre_value = _as_str(parsed_payload.get(genre_key))
                        if genre_value:
                            self._last_llm_chapter_genre = genre_value
                        break
        return _parse_attributions_payload(content)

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
        alias_map = getattr(self, "_chapter_alias_map", {}) or {}
        for quote_index, raw in attributions.items():
            if not (0 <= quote_index < len(spans)):
                continue
            span = spans[quote_index]
            has_emotion_key = ("emotion" in raw) or ("emotionInstruction" in raw)
            emotion = _as_str(raw.get("emotion", raw.get("emotionInstruction")))
            raw_level = _as_str(
                raw.get("emotion_level", raw.get("emotionLevel"))
            ).lower()
            if raw_level not in {"none", "mild", "strong"}:
                raw_level = ""
            if raw_level == "none":
                emotion = ""
            enable_mild_emotions = bool(
                getattr(self.config, "enable_mild_emotions", True)
            )
            if bool(
                getattr(self.config, "filter_neutral_emotions", True)
            ) and _is_neutral_emotion(
                emotion, enable_mild_emotions=enable_mild_emotions
            ):
                emotion = ""
            if emotion:
                span.emotion = emotion
            elif has_emotion_key or raw_level == "none":
                span.emotion = ""
            vocal_tag = sanitize_vocal_tag(
                _as_str(
                    raw.get("vocal", raw.get("vocalTag", raw.get("vocal_tag")))
                )
            )
            if vocal_tag:
                span.vocal_tag = vocal_tag
            if span.emotion:
                if raw_level == "strong" or (
                    raw_level == "mild" and enable_mild_emotions
                ):
                    span.emotion_level = raw_level
                elif any(
                    marker in span.emotion
                    for marker in _EMOTION_PROTECTIVE_MARKERS
                ):
                    span.emotion_level = "strong"
                else:
                    span.emotion_level = (
                        "mild" if enable_mild_emotions else "strong"
                    )
            elif not span.vocal_tag and not any(
                tag in (span.text or "") for tag in OFFICIAL_VOCAL_TAGS
            ):
                span.emotion_level = "none"
            pause_after_ms = _coerce_pause_ms(
                raw.get("pauseAfterMs", raw.get("pause_after_ms"))
            )
            if pause_after_ms is not None:
                span.pause_after_ms = pause_after_ms

            raw_speaker = _as_str(
                raw.get("speaker", raw.get("name", raw.get("character")))
            )
            if "is_dialogue" in raw:
                dialogue_flag: Any = raw.get("is_dialogue")
            else:
                dialogue_flag = raw.get("isDialogue")
            revert_to_narrator = (
                _explicitly_false(dialogue_flag)
                or raw_speaker in {"旁白", "叙述", "强调"}
            )
            if revert_to_narrator:
                # Emphasis quotes are not character dialogue: keep the exact
                # UTF-16 bounds/text and let ``_resolve_all`` bind narration.
                span.is_dialogue = False
                span.speaker = NARRATOR
                span.gender = "U"
                span.voice_id = ""
                span.voice_name = ""
                continue
            # Narration keeps the narrator voice: the LLM may only shape its
            # delivery, never its speaker or voice id.
            if not span.is_dialogue:
                continue
            has_speaker_key = any(
                key in raw for key in ("speaker", "name", "character")
            )
            if has_speaker_key:
                speaker = sanitize_character_name(raw_speaker)
                if speaker:
                    span.speaker = _canonical_speaker(speaker, alias_map)
                    span.is_ephemeral_speaker = _is_generic_minor_name(
                        span.speaker
                    )
                elif _is_ephemeral_minor_title(raw_speaker):
                    span.speaker = raw_speaker.strip()
                    span.is_ephemeral_speaker = True
                else:
                    # Discarded empty/garbage speaker: skip overwriting gender/age/
                    # persona/voice_id so rule-guessed speakers are never polluted.
                    continue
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
    """Parse an LLM JSON payload and report whether it was complete.

    A whole-document ``json.loads`` is attempted first (after Markdown fences
    are removed).  Only when that fails — for example on a truncated response
    — complete objects are salvaged and flagged as incomplete.
    """
    if not raw_content or not raw_content.strip():
        return [], True
    cleaned = _strip_markdown_json(raw_content)
    if not cleaned:
        return [], True
    try:
        parsed = json.loads(cleaned)
    except (TypeError, ValueError):
        parsed = None
    else:
        if isinstance(parsed, Mapping):
            for key in (
                "items",
                "attributions",
                "quotes",
                "characters",
                "data",
            ):
                value = parsed.get(key)
                if isinstance(value, list):
                    return value, True
            return [], True
        if isinstance(parsed, list):
            return parsed, True
        return [], False
    recovered = _recover_attribution_objects(cleaned)
    if recovered:
        return recovered, False
    return [], False


__all__ = [
    "ChapterDirector",
    "GENERIC_SPEAKER",
    "NARRATOR",
    "ScoredVoiceCandidate",
    "compute_segment_seed",
    "rank_voices_for_character",
    "sanitize_character_name",
]
