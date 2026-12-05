#!/usr/bin/env python3
"""Import a standard Breeze voice pack without the desktop HTTP layer.

Usage::

    python scripts/import_voice_pack.py path/to/pack --dry-run
    python scripts/import_voice_pack.py path/to/pack.zip --force

The script reuses :func:`app.pipeline.voice_pack_importer.import_voice_pack`
directly; it never calls ``/api/desktop/*``.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# Running ``python scripts/import_voice_pack.py`` puts ``scripts/`` on
# sys.path; make the repository root importable as well.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.config import load_config  # noqa: E402
from app.pipeline.voice_pack_importer import import_voice_pack  # noqa: E402
from app.providers.breeze_cpp import BreezeCppProvider  # noqa: E402
from app.store.voice_store import VoiceStore  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import a standard Breeze voice pack (directory or .zip)."
    )
    parser.add_argument("pack_path", help="Voice pack directory or .zip archive")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the pack without writing files or registering voices",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite voices that already exist in the catalog",
    )
    parser.add_argument(
        "--voices-dir",
        default=None,
        help="Voices directory (default: resolved_voices_dir() from config)",
    )
    parser.add_argument(
        "--breeze-server-url",
        default=None,
        help="breeze-server base URL (default: breeze_server_url from config)",
    )
    return parser


async def _run(
    args: argparse.Namespace,
    voices_dir: Path,
    seed_wavs_dir: Path,
    server_url: str,
    ffmpeg_bin: str,
) -> dict:
    voice_store = VoiceStore(voices_dir, seed_wavs_dir)
    provider = None if args.dry_run else BreezeCppProvider(base_url=server_url)
    try:
        return await import_voice_pack(
            args.pack_path,
            voice_store=voice_store,
            provider=provider,
            dry_run=args.dry_run,
            force=args.force,
            ffmpeg_bin=ffmpeg_bin,
        )
    finally:
        if provider is not None:
            close = getattr(provider, "close", None)
            if close is not None:
                await close()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()
    voices_dir = (
        Path(args.voices_dir).expanduser()
        if args.voices_dir
        else config.resolved_voices_dir()
    )
    server_url = args.breeze_server_url or getattr(
        config, "breeze_server_url", ""
    )
    seed_wavs_dir = (
        config.resolved_seed_wavs_dir()
        if hasattr(config, "resolved_seed_wavs_dir")
        else voices_dir / "seed_wavs"
    )

    try:
        result = asyncio.run(
            _run(
                args,
                voices_dir,
                seed_wavs_dir,
                server_url,
                getattr(config, "ffmpeg_bin", ""),
            )
        )
    except Exception as exc:  # noqa: BLE001 - report a clean CLI failure
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    print(f"音色包：{result['pack_name']}")
    print(
        f"总计 {result['total']} 个：成功 {result['imported']} 个，"
        f"跳过 {result['skipped']} 个，失败 {result['failed']} 个。"
    )
    if result["cancelled"]:
        print("导入已取消。")
    for warning in result["warnings"]:
        print(f"  警告：{warning}")
    for error in result["errors"]:
        voice_id = error.get("voice_id") or "-"
        print(f"  错误：{voice_id}：{error.get('error') or '未知错误'}", file=sys.stderr)

    if result["imported"] > 0 and not args.dry_run:
        print("已导入新音色，请重启 breeze-server 以加载它们。")

    return 0 if result["failed"] == 0 and not result["cancelled"] else 1


if __name__ == "__main__":
    sys.exit(main())
