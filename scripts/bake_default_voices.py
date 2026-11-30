#!/usr/bin/env python3
"""Bake the 18 standard Mandarin voices into a running Breeze Studio.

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


DEFAULT_VOICES: tuple[VoicePreset, ...] = (
    VoicePreset(
        voice_id="narr_male_steady",
        name="旁白·沉稳男声",
        gender="M",
        age="adult",
        description="成年男声，低沉沉稳，温润厚实，说书人旁白质感，咬字清晰，节奏舒缓，标准普通话。",
        seed=101,
        sample_text="清晨的阳光落在安静的街道上人们开始了新一天平静的生活",
    ),
    VoicePreset(
        voice_id="narr_female_warm",
        name="旁白·温润女声",
        gender="F",
        age="adult",
        description="成年女声，温柔知性，清澈自然，有声书旁白质感，语调平和流畅，标准普通话。",
        seed=102,
        sample_text="夜色慢慢降临窗外的风轻轻吹过树梢带来一阵清凉让人感到安宁",
    ),
    VoicePreset(
        voice_id="char_m_youth_bright",
        name="少年·清朗阳光",
        gender="M",
        age="youth",
        description="少年男声，约十八岁，声音清亮干净，活泼元气，略带朝气与少年感，标准普通话。",
        seed=201,
        sample_text="操场上传来阵阵笑声年轻的身影在阳光下奔跑追逐一直向前",
    ),
    VoicePreset(
        voice_id="char_m_youth_steady",
        name="青年·沉稳男主",
        gender="M",
        age="youth",
        description="青年男声，二十五岁左右，沉稳克制，磁性清朗，成熟理性，适合男主角，标准普通话。",
        seed=202,
        sample_text="他站在窗前看着远处的灯火思索着明天要走的路方向和选择",
    ),
    VoicePreset(
        voice_id="char_m_adult_gentle",
        name="公子·温润儒雅",
        gender="M",
        age="adult",
        description="青年男声，儒雅书生气质，语气温柔亲切，清润柔和，不急不躁，标准普通话。",
        seed=203,
        sample_text="书房里飘着淡淡的墨香他翻开旧书轻声读起当年的诗句和往事",
    ),
    VoicePreset(
        voice_id="char_m_adult_cold",
        name="强者·冷峻低沉",
        gender="M",
        age="adult",
        description="成年男声，声线冷峻疏离，低沉有压迫感，冷静强势，咬字干脆，标准普通话。",
        seed=204,
        sample_text="门外的脚步声渐渐停住他抬眼看向来人神色没有一点变化",
    ),
    VoicePreset(
        voice_id="char_m_adult_uncle",
        name="大叔·成熟厚实",
        gender="M",
        age="adult",
        description="中年男声，四十岁左右，低沉厚实，沉稳可靠，略带沧桑感，标准普通话。",
        seed=205,
        sample_text="炉火映着老屋的木墙他端起热茶慢慢讲起从前的故事和岁月",
    ),
    VoicePreset(
        voice_id="char_m_adult_rough",
        name="大汉·粗犷豪迈",
        gender="M",
        age="adult",
        description="成年男声，嗓音粗犷浑厚，中气十足，豪爽直率，略带沙哑，标准普通话。",
        seed=206,
        sample_text="山道上的风卷起尘土他扛着行囊大步走在队伍的最前面不曾停",
    ),
    VoicePreset(
        voice_id="char_m_adult_sly",
        name="谋士·阴柔诡谲",
        gender="M",
        age="adult",
        description="成年男声，声线偏细微冷，语调轻缓克制，略带城府与捉摸不透之感，标准普通话。",
        seed=207,
        sample_text="他垂下眼睫掩去眼底的算计随后缓缓开口说出一句寻常话",
    ),
    VoicePreset(
        voice_id="char_m_elder_sage",
        name="长老·苍老沧桑",
        gender="M",
        age="elder",
        description="老年男声，六十五岁以上，苍老沙哑，语速沉稳缓慢，厚重有威严，标准普通话。",
        seed=208,
        sample_text="老人拄着木杖坐在石阶上讲述那些早已远去的山川旧事与故人",
    ),
    VoicePreset(
        voice_id="char_f_youth_lively",
        name="少女·元气活泼",
        gender="F",
        age="youth",
        description="少女女声，约十七岁，清脆甜美，活泼机灵，俏皮元气，标准普通话。",
        seed=301,
        sample_text="她抱着书本跑过走廊笑着和同学说起刚听到的新鲜事情和笑话",
    ),
    VoicePreset(
        voice_id="char_f_youth_sweet",
        name="邻家·软糯甜美",
        gender="F",
        age="youth",
        description="少女女声，声音柔和甜润，轻快灵动，天真亲切，标准普通话。",
        seed=302,
        sample_text="邻家的女孩端着一盘点心轻轻敲门声音软软地问候着大家",
    ),
    VoicePreset(
        voice_id="char_f_adult_cold",
        name="御姐·清冷高傲",
        gender="F",
        age="adult",
        description="成年女声，清冷御姐声线，声色偏低清冽，冷静疏离，干脆强势，标准普通话。",
        seed=303,
        sample_text="她站在楼梯高处俯视众人语气平静地宣布了今晚最后的决定",
    ),
    VoicePreset(
        voice_id="char_f_adult_gentle",
        name="佳人·温柔知性",
        gender="F",
        age="adult",
        description="成年女声，温柔柔和，亲切暖心，语调舒缓优雅，富有关怀感，标准普通话。",
        seed=304,
        sample_text="她坐在灯下缝补衣裳偶尔抬头望向门口等着家人归来吃饭",
    ),
    VoicePreset(
        voice_id="char_f_adult_capable",
        name="干练·成熟女强",
        gender="F",
        age="adult",
        description="成年女声，三十岁左右，干练利落，吐字清晰有力，成熟自信，标准普通话。",
        seed=305,
        sample_text="会议开始前她快速整理好材料条理清楚地汇报了本周进展",
    ),
    VoicePreset(
        voice_id="char_f_adult_charm",
        name="妖女·妩媚慵懒",
        gender="F",
        age="adult",
        description="成年女声，声线慵懒带笑，音色柔媚富有变化，略带戏谑与神秘感，标准普通话。",
        seed=306,
        sample_text="她倚在窗边轻轻晃着手中的酒杯语调慵懒地说着几句玩笑话",
    ),
    VoicePreset(
        voice_id="char_f_elder_kind",
        name="婆婆·慈祥老妪",
        gender="F",
        age="elder",
        description="老年女声，六十五岁以上，声线微哑苍老，语速偏慢，慈祥温和，标准普通话。",
        seed=307,
        sample_text="奶奶坐在院中晒着太阳慢声细语地叮嘱晚归的儿孙添衣保暖",
    ),
    VoicePreset(
        voice_id="char_u_system_ai",
        name="系统·冷静机械",
        gender="U",
        age="adult",
        description="中性理性声线，冷静平稳的系统助手电子提示音风格，语调无情绪起伏，咬字极清晰，标准普通话。",
        seed=401,
        sample_text="系统已完成数据校验当前任务正在运行请稍后查看结果信息",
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
        description="Bake the 18 standard Mandarin voices into Breeze Studio."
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
