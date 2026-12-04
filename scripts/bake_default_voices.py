#!/usr/bin/env python3
"""Bake the 36 standard Mandarin voices into a running Breeze Studio.

The script is standalone (it does not import ``app``) so it can be used from any
Python environment that has ``httpx`` installed:

    python scripts/bake_default_voices.py --dry-run
    python scripts/bake_default_voices.py --token "$BREEZE_STUDIO_TOKEN"
    python scripts/bake_default_voices.py --only narr_male_steady,旁白·温润女声,3 --force
"""

import argparse
import os
import sys
from dataclasses import dataclass
from typing import Any, Sequence

import httpx

DEFAULT_STUDIO_URL = "http://127.0.0.1:8081"
DEFAULT_CFG_SCALE = 3.5
VOICES_ENDPOINT = "/v1/voices"
BAKE_ENDPOINT = "/api/studio/voices/bake"
REQUEST_TIMEOUT = 600.0
DRY_RUN_TIMEOUT = 3.0


@dataclass(frozen=True)
class VoicePreset:
    """One stock voice preset shipped with InkPaper."""

    voice_id: str
    name: str
    gender: str
    age: str
    description: str
    seed: int
    sample_text: str
    tags: tuple[str, ...] = ()
    is_narrator: bool = False
    language: str = "zh"
    category: str = "character"


DEFAULT_VOICES: tuple[VoicePreset, ...] = (
    VoicePreset(
        voice_id="narr_male_steady",
        name="旁白·沉稳男声",
        gender="M",
        age="adult",
        description="成年男声，低沉沉稳，温润厚实，说书人旁白质感，咬字清晰，节奏舒缓，标准普通话。",
        seed=101,
        sample_text="清晨的阳光落在安静的街道上，人们开始了新一天平静的生活。",
        tags=("旁白", "说书", "沉稳", "低沉", "厚实"),
        is_narrator=True,
        category="narrator",
    ),
    VoicePreset(
        voice_id="narr_female_warm",
        name="旁白·温润女声",
        gender="F",
        age="adult",
        description="成年女声，温柔知性，清澈自然，有声书旁白质感，语调平和流畅，标准普通话。",
        seed=102,
        sample_text="夜色慢慢降临，窗外的风轻轻吹过树梢，带来一阵清凉，让人感到安宁。",
        tags=("旁白", "温柔", "知性", "自然", "清澈"),
        is_narrator=True,
        category="narrator",
    ),
    VoicePreset(
        voice_id="char_m_youth_bright",
        name="少年·清朗阳光",
        gender="M",
        age="youth",
        description="少年男声，约十八岁，声音清亮干净，活泼元气，略带朝气与少年感，标准普通话。",
        seed=201,
        sample_text="操场上传来阵阵笑声，年轻的身影在阳光下奔跑追逐，一路向前！",
        tags=("少年", "阳光", "活泼", "元气", "清亮"),
    ),
    VoicePreset(
        voice_id="char_m_youth_steady",
        name="青年·沉稳男主",
        gender="M",
        age="youth",
        description="青年男声，二十五岁左右，沉稳克制，磁性清朗，成熟理性，适合男主角，标准普通话。",
        seed=202,
        sample_text="他站在窗前，看着远处的灯火，思索着明天要走的路和心里的选择。",
        tags=("青年", "男主", "沉稳", "克制", "磁性"),
    ),
    VoicePreset(
        voice_id="char_m_adult_gentle",
        name="公子·温润儒雅",
        gender="M",
        age="adult",
        description="成年男声，儒雅书生气质，语气温柔亲切，清润柔和，不急不躁，标准普通话。",
        seed=203,
        sample_text="书房里飘着淡淡的墨香，他翻开旧书，轻声读起当年的诗句与往事。",
        tags=("儒雅", "书生", "公子", "温润", "清润"),
    ),
    VoicePreset(
        voice_id="char_m_adult_cold",
        name="强者·冷峻低沉",
        gender="M",
        age="adult",
        description="成年男声，声线冷峻疏离，低沉有压迫感，冷静强势，咬字干脆，标准普通话。",
        seed=204,
        sample_text="门外的脚步声渐渐停住，他抬眼看向来人，神色没有一丝变化。",
        tags=("冷峻", "低沉", "强势", "疏离", "冷静"),
    ),
    VoicePreset(
        voice_id="char_m_adult_uncle",
        name="大叔·成熟厚实",
        gender="M",
        age="adult",
        description="中年男声，四十岁左右，低沉厚实，沉稳可靠，略带风霜感，标准普通话。",
        seed=205,
        sample_text="炉火映着老屋的木墙，他端起热茶，慢慢讲起从前的故事和岁月。",
        tags=("大叔", "成熟", "厚实", "沉稳", "可靠"),
    ),
    VoicePreset(
        voice_id="char_m_adult_rough",
        name="大汉·粗犷豪迈",
        gender="M",
        age="adult",
        description="成年男声，嗓音粗犷浑厚，中气十足，豪爽直率，略带沙哑，标准普通话。",
        seed=206,
        sample_text="山道上的风卷起尘土，他扛着行囊，大步走在队伍的最前面，不曾停歇！",
        tags=("粗犷", "豪迈", "浑厚", "豪爽", "沙哑"),
    ),
    VoicePreset(
        voice_id="char_m_adult_sly",
        name="谋士·阴柔诡谲",
        gender="M",
        age="adult",
        description="成年男声，声线偏细微冷，语调轻缓克制，略带城府与捉摸不透之感，标准普通话。",
        seed=207,
        sample_text="他垂下眼睫，掩去眼底的算计，随后缓缓开口，说出一句寻常的话。",
        tags=("阴柔", "诡谲", "谋士", "城府", "算计"),
    ),
    VoicePreset(
        voice_id="char_m_elder_sage",
        name="长老·苍老沧桑",
        gender="M",
        age="elder",
        description="老年男声，六十五岁以上，苍老沙哑，语速沉稳缓慢，厚重有威严，标准普通话。",
        seed=208,
        sample_text="老人拄着木杖坐在石阶上，讲述那些早已远去的山川旧事与故人。",
        tags=("长老", "苍老", "沧桑", "沙哑", "沉稳"),
    ),
    VoicePreset(
        voice_id="char_f_youth_lively",
        name="少女·元气活泼",
        gender="F",
        age="youth",
        description="少女女声，约十七岁，清脆甜美，活泼机灵，俏皮元气，标准普通话。",
        seed=301,
        sample_text="她抱着书本跑过走廊，笑着和同学说起刚听到的新鲜事和笑话。",
        tags=("少女", "活泼", "元气", "机灵", "俏皮"),
    ),
    VoicePreset(
        voice_id="char_f_youth_sweet",
        name="邻家·软糯甜美",
        gender="F",
        age="youth",
        description="少女女声，声音柔和甜润，轻快灵动，天真亲切，标准普通话。",
        seed=302,
        sample_text="邻家的女孩端着一盘点心，轻轻敲门，声音软软地问候着大家。",
        tags=("少女", "甜美", "邻家", "软糯", "亲切"),
    ),
    VoicePreset(
        voice_id="char_f_adult_cold",
        name="御姐·清冷高傲",
        gender="F",
        age="adult",
        description="成年女声，清冷御姐声线，声色偏低清冽，冷静疏离，干脆强势，标准普通话。",
        seed=303,
        sample_text="她站在楼梯高处俯视众人，语气平静地宣布了今晚最后的决定。",
        tags=("御姐", "清冷", "高傲", "疏离", "强势"),
    ),
    VoicePreset(
        voice_id="char_f_adult_gentle",
        name="佳人·温柔知性",
        gender="F",
        age="adult",
        description="成年女声，温柔柔和，亲切暖心，语调舒缓优雅，富有关怀感，标准普通话。",
        seed=304,
        sample_text="她坐在灯下缝补衣裳，偶尔抬头望向门口，等着家人归来吃饭。",
        tags=("温柔", "知性", "柔和", "优雅", "亲切"),
    ),
    VoicePreset(
        voice_id="char_f_adult_capable",
        name="干练·成熟女强",
        gender="F",
        age="adult",
        description="成年女声，三十岁左右，干练利落，吐字清晰有力，成熟自信，标准普通话。",
        seed=305,
        sample_text="会议开始前，她快速整理好材料，条理清楚地汇报了本周的进展。",
        tags=("干练", "利落", "女强", "成熟", "强势"),
    ),
    VoicePreset(
        voice_id="char_f_adult_charm",
        name="妖女·妩媚慵懒",
        gender="F",
        age="adult",
        description="成年女声，声线慵懒带笑，音色柔媚富有变化，略带戏谑与神秘感，标准普通话。",
        seed=306,
        sample_text="她倚在窗边，轻轻晃着手中的酒杯，语调慵懒地说着几句玩笑话。",
        tags=("妩媚", "慵懒", "妖女", "戏谑", "风情"),
    ),
    VoicePreset(
        voice_id="char_f_elder_kind",
        name="婆婆·慈祥老妪",
        gender="F",
        age="elder",
        description="老年女声，六十五岁以上，声线微哑苍老，语速偏慢，慈祥温和，标准普通话。",
        seed=307,
        sample_text="奶奶坐在院中晒着太阳，慢声细语地叮嘱晚归的儿孙添衣保暖。",
        tags=("婆婆", "慈祥", "苍老", "温和", "长辈"),
    ),
    VoicePreset(
        voice_id="char_m_elder_stern",
        name="宗主·威严老者",
        gender="M",
        age="elder",
        description="老年男声，七十岁上下，声如洪钟，威严强势，语气不容置疑，标准普通话。",
        seed=209,
        sample_text="老夫执掌宗门数十载，一言既出，无人敢驳，你可知其中分量！",
        tags=("威严", "洪亮", "强势", "长辈", "宗主"),
    ),
    VoicePreset(
        voice_id="char_m_elder_sly",
        name="怪老头·沙哑狡黠",
        gender="M",
        age="elder",
        description="老年男声，七十多岁，嗓音沙哑沧桑，语调古怪狡黠，透着几分邪气，标准普通话。",
        seed=210,
        sample_text="嘿嘿，小娃娃，你可知道这山里头的规矩？老夫说了才算数哟。",
        tags=("沙哑", "狡黠", "怪诞", "沧桑", "反派"),
    ),
    VoicePreset(
        voice_id="char_m_youth_arrogant",
        name="纨绔·桀骜轻狂",
        gender="M",
        age="youth",
        description="青年男声，二十岁左右，桀骜轻狂，语气傲慢挑衅，带着少爷脾性，标准普通话。",
        seed=211,
        sample_text="就凭你们也敢拦我的路？本少爷今日偏要走这一趟，看谁敢多嘴！",
        tags=("桀骜", "轻狂", "傲慢", "挑衅", "少爷"),
    ),
    VoicePreset(
        voice_id="char_f_youth_cold",
        name="剑姬·冷冽少女",
        gender="F",
        age="youth",
        description="少女女声，约十七岁，清冷倔强，语气干脆冷冽，不近人情，标准普通话。",
        seed=308,
        sample_text="剑已出鞘，废话少说，你若再敢上前一步，我可不会手下留情。",
        tags=("清冷", "倔强", "少女", "干脆", "冷冽"),
    ),
    VoicePreset(
        voice_id="char_f_adult_warm_sister",
        name="师姐·飒爽明快",
        gender="F",
        age="adult",
        description="成年女声，三十岁左右，飒爽爽朗，语气明快亲切，大方自然，标准普通话。",
        seed=309,
        sample_text="小师弟别怕，有师姐在呢，这一路风霜雨雪，我陪你一起闯过去！",
        tags=("飒爽", "爽朗", "亲切", "大方", "英气"),
    ),
    VoicePreset(
        voice_id="char_f_elder_stern",
        name="太后·威严老妇",
        gender="F",
        age="elder",
        description="老年女声，七十岁上下，威严凌厉，语气沉稳有力，不怒自威，标准普通话。",
        seed=310,
        sample_text="哀家说的话，就是这宫里的规矩，谁若不服，尽管站出来试试！",
        tags=("威严", "凌厉", "沉稳", "长辈", "强势"),
    ),
    VoicePreset(
        voice_id="char_u_system_ai",
        name="系统·冷静机械",
        gender="U",
        age="adult",
        description="中性理性声线，冷静平稳的系统助手电子提示音风格，语调无情绪起伏，咬字极清晰，标准普通话。",
        seed=401,
        sample_text="系统已完成数据校验，当前任务正在运行，请稍后查看结果信息。",
        tags=("系统", "机械", "冷静", "中性", "电子"),
        category="system",
    ),
    VoicePreset(
        voice_id="narr_male_suspense",
        name="旁白·悬疑低沉",
        gender="M",
        age="adult",
        description="成年男声，声线低沉富有磁感，节奏克制冷静，带悬疑叙事张力，标准普通话。",
        seed=103,
        sample_text="午夜十二点的钟声刚落，走廊尽头的灯光忽然闪了一下，整栋楼陷入寂静。",
        tags=("旁白", "悬疑", "低沉", "克制", "磁感"),
        is_narrator=True,
        category="narrator",
    ),
    VoicePreset(
        voice_id="narr_male_doc",
        name="旁白·纪实播讲",
        gender="M",
        age="middle",
        description="中年男声，四十岁左右，嗓音醇厚大气，吐字沉稳精准，纪录片旁白质感，标准普通话。",
        seed=104,
        sample_text="穿过绵延千里的河谷与群山，古老的商道至今仍留存着岁月刻下的痕迹。",
        tags=("旁白", "纪实", "厚重", "大气", "纪录片"),
        is_narrator=True,
        category="narrator",
    ),
    VoicePreset(
        voice_id="char_m_child_bright",
        name="男童·清脆灵动",
        gender="M",
        age="child",
        description="八岁左右男童声线，声音清脆稚嫩，语气天真好奇，语调灵动活泼，标准普通话。",
        seed=501,
        sample_text="妈妈快看，树梢上停着一只蓝色的小鸟，它好像正在冲着我们唱歌呢！",
        tags=("童声", "男童", "清脆", "天真", "活泼"),
        category="character",
    ),
    VoicePreset(
        voice_id="char_f_child_sweet",
        name="女童·软萌可爱",
        gender="F",
        age="child",
        description="七岁左右女童声线，声音软糯清甜，略带奶音，纯真乖巧，标准普通话。",
        seed=502,
        sample_text="哥哥今天讲的故事真好听，等明天放学回来，你还能再给我讲一段吗？",
        tags=("童声", "女童", "软萌", "奶音", "可爱"),
        category="character",
    ),
    VoicePreset(
        voice_id="char_m_urban_lead",
        name="都市·清朗男主",
        gender="M",
        age="youth",
        description="青年男声，二十六岁左右，现代都市质感，声音自然松弛，干净利落有亲和力，标准普通话。",
        seed=601,
        sample_text="咖啡刚端上来，我们先对一下今天下午的方案，剩下的细节等开完会再聊。",
        tags=("都市", "现代", "男主", "清朗", "自然"),
        category="character",
    ),
    VoicePreset(
        voice_id="char_f_urban_lead",
        name="都市·明快女主",
        gender="F",
        age="youth",
        description="青年女声，二十五岁左右，现代都市女性声线，咬字清晰自然，轻快大方，标准普通话。",
        seed=602,
        sample_text="别急，我把资料都发你邮箱了，先吃口热饭，下午我们一起把这件事收尾。",
        tags=("都市", "现代", "女主", "明快", "自然"),
        category="character",
    ),
    VoicePreset(
        voice_id="char_m_urban_exec",
        name="职场·沉稳精英",
        gender="M",
        age="middle",
        description="中年男声，三十五岁左右，声线稳健干练，语气冷静果断，商务精英气质，标准普通话。",
        seed=603,
        sample_text="数据已经很清楚了，接下来两周集中资源推进核心版本，其余需求顺延处理。",
        tags=("职场", "精英", "沉稳", "理性", "商务"),
        category="character",
    ),
    VoicePreset(
        voice_id="char_f_urban_warm",
        name="职场·知性前辈",
        gender="F",
        age="middle",
        description="中年女声，三十五岁左右，音色温润从容，有分寸感与说服力，语调沉静自然，标准普通话。",
        seed=604,
        sample_text="这件事不用太焦虑，把关键节点先列出来，按优先级一步一步落实就能解决。",
        tags=("职场", "知性", "从容", "温和", "成熟"),
        category="character",
    ),
    VoicePreset(
        voice_id="pod_male_chat",
        name="播客·轻松对谈男",
        gender="M",
        age="youth",
        description="青年男声，播客主持人风格，口语化自然松弛，节奏轻快有互动感，标准普通话。",
        seed=701,
        sample_text="哈喽大家好，欢迎回到今天的节目，这期我们想聊聊最近特别火的一个话题。",
        tags=("播客", "聊天", "轻松", "口语", "松弛"),
        category="podcast",
    ),
    VoicePreset(
        voice_id="pod_female_chat",
        name="播客·暖心对谈女",
        gender="F",
        age="youth",
        description="青年女声，播客对谈风格，声音温暖亲切，像朋友聊天般自然流畅，标准普通话。",
        seed=702,
        sample_text="听完你刚才那段经历，我特别有共鸣，其实很多人都会在那个阶段犹豫很久。",
        tags=("播客", "聊天", "暖心", "亲切", "自然"),
        category="podcast",
    ),
    VoicePreset(
        voice_id="char_f_bilingual",
        name="双语·清澈知性女",
        gender="F",
        age="adult",
        description="成年女声，中英双语发音清晰自然，音色清澈干练，适合双语播报与现代读物。",
        seed=703,
        sample_text="今天我们来看 Studio Workbench 的核心设计思路，整体以简洁高效为主。",
        tags=("双语", "英文", "知性", "清晰", "现代"),
        is_narrator=True,
        language="zh-en",
        category="narrator",
    ),
    VoicePreset(
        voice_id="char_m_humor_pal",
        name="配角·风趣市井男",
        gender="M",
        age="adult",
        description="成年男声，语调活泛接地气，略带几分幽默调侃与烟火气，节奏轻快，标准普通话。",
        seed=605,
        sample_text="哎哟我的老哥，这事儿你早说呀，要是早半个钟头打电话，我肯定顺路捎给你！",
        tags=("风趣", "搞笑", "接地气", "爽朗", "配角"),
        category="character",
    ),
)


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _format_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        detail = exc.response.text.strip().replace("\n", " ")
        if len(detail) > 200:
            detail = detail[:200] + "..."
        return f"HTTP {exc.response.status_code} {detail}".strip()
    return f"{type(exc).__name__}: {exc}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bake the 36 standard Mandarin voices into Breeze Studio."
    )
    parser.add_argument(
        "--studio-url",
        default=DEFAULT_STUDIO_URL,
        help=f"Breeze Studio base URL (default: {DEFAULT_STUDIO_URL})",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("BREEZE_STUDIO_TOKEN", ""),
        help="Studio token sent as X-Studio-Token (default: $BREEZE_STUDIO_TOKEN)",
    )
    parser.add_argument(
        "--cfg-scale",
        type=float,
        default=DEFAULT_CFG_SCALE,
        help=f"Voice Design guidance scale (default: {DEFAULT_CFG_SCALE})",
    )
    parser.add_argument(
        "--only",
        default="",
        help="Comma separated voice_id / name / 1-based index selectors",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-bake voices that already exist",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the selected voice list; works without a running Studio",
    )
    return parser


def select_voices(presets: Sequence[VoicePreset], only: str) -> list[VoicePreset]:
    """Filter ``presets`` with comma separated id/name/1-based index selectors."""
    selectors = [item.strip() for item in (only or "").split(",") if item.strip()]
    if not selectors:
        return list(presets)

    by_id = {preset.voice_id: preset for preset in presets}
    by_name = {preset.name: preset for preset in presets}
    selected: list[VoicePreset] = []
    seen: set[str] = set()
    unknown: list[str] = []
    for selector in selectors:
        preset = None
        if selector.isdigit():
            index = int(selector)
            if 1 <= index <= len(presets):
                preset = presets[index - 1]
        else:
            preset = by_id.get(selector) or by_name.get(selector)
        if preset is None:
            unknown.append(selector)
        elif preset.voice_id not in seen:
            seen.add(preset.voice_id)
            selected.append(preset)
    if unknown:
        raise ValueError(f"unknown --only selector(s): {', '.join(unknown)}")
    return selected


def find_voice(
    voices: Sequence[dict[str, Any]], preset: VoicePreset, voice_id: str = ""
) -> dict[str, Any] | None:
    """Return an existing voice matched by id first, then by display ``name``.

    Upstream may register a self-generated id, so the display name is the
    fallback identity used to avoid duplicate registrations. ``voice_id`` lets
    callers prefer the id returned by a bake response.
    """
    for candidate in (voice_id, preset.voice_id):
        if not candidate:
            continue
        for voice in voices:
            if _text(voice.get("voice_id")) == candidate:
                return voice
    for voice in voices:
        if _text(voice.get("name")) == preset.name:
            return voice
    return None


def find_voice_by_id(
    voices: Sequence[dict[str, Any]], voice_id: str
) -> dict[str, Any] | None:
    for voice in voices:
        if _text(voice.get("voice_id")) == voice_id:
            return voice
    return None


def fetch_voices(client: httpx.Client) -> list[dict[str, Any]]:
    response = client.get(VOICES_ENDPOINT)
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, dict):
        payload = payload.get("voices")
    if not isinstance(payload, list):
        raise ValueError("GET /v1/voices returned an unexpected payload")
    return [item for item in payload if isinstance(item, dict)]


def _new_client(args: argparse.Namespace, timeout: float) -> httpx.Client:
    headers: dict[str, str] = {}
    token = (args.token or "").strip()
    if token:
        headers["X-Studio-Token"] = token
    return httpx.Client(
        base_url=args.studio_url.rstrip("/"),
        headers=headers,
        trust_env=False,
        timeout=timeout,
    )


def run_dry(args: argparse.Namespace, presets: Sequence[VoicePreset]) -> int:
    """Print the selected presets; offline is the normal dry-run situation."""
    existing: list[dict[str, Any]] = []
    offline_note = ""
    try:
        with _new_client(args, DRY_RUN_TIMEOUT) as client:
            existing = fetch_voices(client)
    except Exception as exc:  # Offline must never fail a dry run.
        offline_note = _format_error(exc)

    print(f"=== 标准音色烘焙清单（dry-run，共 {len(presets)} 个）===")
    print(
        f"{'序号':<4} {'voice_id':<24} {'名称':<16} "
        f"{'性别':<4} {'年龄':<6} {'seed':<5} 动作"
    )
    pending = 0
    skipped = 0
    for index, preset in enumerate(presets, 1):
        match = find_voice(existing, preset) if existing else None
        skip = bool(match) and not args.force
        action = "跳过（已存在）" if skip else "烘焙"
        if skip:
            skipped += 1
        else:
            pending += 1
        print(
            f"{index:<4} {preset.voice_id:<24} {preset.name:<16} "
            f"{preset.gender:<4} {preset.age:<6} {preset.seed:<5} {action}"
        )
    if offline_note:
        print(f"\n服务不可用，已跳过在线判重：{offline_note}")
    print(
        f"\n合计 {len(presets)} 个：待烘焙 {pending} 个，"
        f"已存在跳过 {skipped} 个。dry-run 未发送烘焙请求。"
    )
    return 0


def run_bake(args: argparse.Namespace, presets: Sequence[VoicePreset]) -> int:
    with _new_client(args, REQUEST_TIMEOUT) as client:
        try:
            existing = fetch_voices(client)
        except Exception as exc:
            print(
                f"错误：无法读取 {args.studio_url}{VOICES_ENDPOINT}：{_format_error(exc)}",
                file=sys.stderr,
            )
            print("请先启动 Breeze Studio，或使用 --dry-run 查看离线清单。", file=sys.stderr)
            return 1

        pending: list[VoicePreset] = []
        skipped_ids: dict[str, str] = {}
        for preset in presets:
            match = None if args.force else find_voice(existing, preset)
            if match is None:
                pending.append(preset)
            else:
                skipped_ids[preset.voice_id] = (
                    _text(match.get("voice_id")) or preset.voice_id
                )
                print(
                    f"跳过已存在：{preset.name}（{preset.voice_id} -> "
                    f"{skipped_ids[preset.voice_id]}）"
                )

        registered: dict[str, str] = {}
        failures: dict[str, str] = {}

        # Bake serially: each POST returns after the upstream registration is done.
        for index, preset in enumerate(pending, 1):
            print(
                f"[{index}/{len(pending)}] 烘焙 {preset.name}（{preset.voice_id}）...",
                flush=True,
            )
            payload = {
                "voice_id": preset.voice_id,
                "name": preset.name,
                "description": preset.description,
                "sample_text": preset.sample_text,
                "gender": preset.gender,
                "age": preset.age,
                "cfg_scale": args.cfg_scale,
                "seed": preset.seed,
                "save": True,
                "tags": list(preset.tags),
                "is_narrator": preset.is_narrator,
                "language": preset.language,
                "category": preset.category,
            }
            try:
                response = client.post(BAKE_ENDPOINT, json=payload)
                response.raise_for_status()
                body = response.json()
            except Exception as exc:
                reason = _format_error(exc)
                failures[preset.voice_id] = reason
                print(f"  失败：{reason}", file=sys.stderr)
                continue
            actual_id = _text(body.get("voice_id")) if isinstance(body, dict) else ""
            registered[preset.voice_id] = actual_id or preset.voice_id
            print(f"  完成：{preset.name} -> {registered[preset.voice_id]}")

        final_voices: list[dict[str, Any]] | None
        verification_error = ""
        try:
            final_voices = fetch_voices(client)
        except Exception as exc:
            final_voices = None
            verification_error = _format_error(exc)
            print(
                f"错误：烘焙后无法读取音色列表，跳过核验：{verification_error}",
                file=sys.stderr,
            )

        rows: list[tuple[int, VoicePreset, str, str]] = []
        success = 0
        skipped = 0
        failed = 0
        for index, preset in enumerate(presets, 1):
            actual_id = registered.get(preset.voice_id) or skipped_ids.get(
                preset.voice_id, ""
            )
            if preset.voice_id in failures:
                status = "失败"
                failed += 1
            elif final_voices is None:
                status = "失败"
                failed += 1
            else:
                if preset.voice_id in skipped_ids:
                    entry = find_voice(
                        final_voices, preset, skipped_ids[preset.voice_id]
                    )
                else:
                    expected_id = registered.get(preset.voice_id) or preset.voice_id
                    entry = find_voice_by_id(final_voices, expected_id)
                if entry is None:
                    failures[preset.voice_id] = "未在 /v1/voices 中找到"
                    status = "失败"
                    failed += 1
                else:
                    actual_id = (
                        _text(entry.get("voice_id"))
                        or registered.get(preset.voice_id)
                        or preset.voice_id
                    )
                    missing = [
                        field
                        for field in ("gender", "age")
                        if not _text(entry.get(field))
                    ]
                    if missing:
                        hint = (
                            "（已存在，可用 --force 重新烘焙）"
                            if preset.voice_id in skipped_ids
                            else ""
                        )
                        failures[preset.voice_id] = (
                            f"缺少字段 {'/'.join(missing)}{hint}"
                        )
                        status = "失败"
                        failed += 1
                    elif preset.voice_id in skipped_ids:
                        status = "跳过"
                        skipped += 1
                    else:
                        status = "成功"
                        success += 1
            rows.append((index, preset, actual_id, status))

        print("\n=== 烘焙结果汇总 ===")
        print(
            f"{'序号':<4} {'voice_id':<24} {'名称':<16} "
            f"{'性别/年龄':<10} {'实际注册 voice_id':<26} 状态"
        )
        for index, preset, actual_id, status in rows:
            print(
                f"{index:<4} {preset.voice_id:<24} {preset.name:<16} "
                f"{preset.gender + '/' + preset.age:<10} "
                f"{actual_id or '-':<26} {status}"
            )
        print(
            f"\n成功 {success} 个，跳过 {skipped} 个，"
            f"失败 {failed} 个，合计 {len(presets)} 个。"
        )
        for preset in presets:
            reason = failures.get(preset.voice_id)
            if reason:
                print(f"  - {preset.name}（{preset.voice_id}）：{reason}", file=sys.stderr)
        return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        selected = select_voices(DEFAULT_VOICES, args.only)
    except ValueError as exc:
        parser.error(str(exc))
    if args.dry_run:
        return run_dry(args, selected)
    return run_bake(args, selected)


if __name__ == "__main__":
    sys.exit(main())
