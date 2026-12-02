"""Clean polluted cast entries and mismatched voice bindings in ``book_*.json``.

Usage::

    python scripts/clean_dirty_casts.py --dry-run
    python scripts/clean_dirty_casts.py --apply
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

_STUDIO_ROOT = Path(__file__).resolve().parent.parent
if str(_STUDIO_ROOT) not in sys.path:
    sys.path.insert(0, str(_STUDIO_ROOT))

from app.pipeline.director import (  # noqa: E402
    _is_narrator_voice,
    _is_system_ai_character,
    _is_system_ai_voice,
    _VoiceInfo,
    _coerce_voice,
    _normalize_gender,
    sanitize_character_name,
)
from app.store.cast_store import CastStore, _DISALLOWED_CAST_NAMES  # noqa: E402


def _infer_voice_gender_from_id(voice_id: str) -> str:
    lowered = voice_id.lower()
    if lowered.startswith("char_f_") or "_female" in lowered:
        return "F"
    if lowered.startswith("char_m_") or "_male" in lowered:
        return "M"
    if lowered == "char_u_system_ai" or lowered.startswith("char_u_"):
        return "U"
    return ""


def _load_voice_map(voices_meta: Path | None) -> dict[str, _VoiceInfo]:
    if voices_meta is None or not voices_meta.is_file():
        return {}
    try:
        payload = json.loads(voices_meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = payload.get("voices", []) if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        return {}
    result: dict[str, _VoiceInfo] = {}
    for index, raw in enumerate(entries):
        voice = _coerce_voice(raw, index)
        if voice is not None and voice.voice_id:
            result[voice.voice_id] = voice
    return result


def clean_cast_entries(
    raw_entries: list[dict[str, Any]],
    voice_map: dict[str, _VoiceInfo] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return ``(cleaned_entries, change_descriptions)`` for one cast file."""
    voices = voice_map or {}
    cleaned: list[dict[str, Any]] = []
    changes: list[str] = []

    for raw in raw_entries:
        if not isinstance(raw, dict):
            continue
        entry = dict(raw)
        name = str(entry.get("name") or "").strip()
        locked = bool(entry.get("lockedByUser", entry.get("locked_by_user", False)))
        line_count = int(entry.get("lineCount", entry.get("line_count", 0)) or 0)

        if not name or name in _DISALLOWED_CAST_NAMES:
            changes.append(f"drop disallowed entry: {name!r}")
            continue

        if (
            not locked
            and line_count <= 5
            and sanitize_character_name(name, strict_rule=True) is None
        ):
            changes.append(
                f"drop dirty rule-layer entry: {name!r} (lineCount={line_count})"
            )
            continue

        voice_id = str(entry.get("voice_id") or entry.get("voiceId") or "").strip()
        if voice_id and not locked:
            gender = _normalize_gender(entry.get("gender"))
            persona = str(entry.get("persona") or "")
            raw_tags = entry.get("personaTags") or []
            tags = [str(tag) for tag in raw_tags if tag] if isinstance(raw_tags, list) else []
            voice = voices.get(voice_id)

            clear_reason = ""
            if voice is not None and _is_narrator_voice(voice):
                clear_reason = f"narrator voice {voice_id}"
            elif (
                voice_id == "char_u_system_ai"
                or (voice is not None and _is_system_ai_voice(voice))
            ) and not _is_system_ai_character(name, persona, tags):
                clear_reason = f"non-system character bound to system voice {voice_id}"
            else:
                voice_gender = (
                    voice.gender
                    if voice is not None and voice.gender in {"M", "F", "U"}
                    else _infer_voice_gender_from_id(voice_id)
                )
                if gender in {"M", "F"} and voice_gender in {"M", "F"} and gender != voice_gender:
                    clear_reason = (
                        f"gender conflict ({gender} vs voice {voice_id}:{voice_gender})"
                    )

            if clear_reason:
                entry["voice_id"] = ""
                if "voiceId" in entry:
                    entry["voiceId"] = ""
                entry["voiceName"] = ""
                changes.append(f"clear voice for {name!r}: {clear_reason}")

        cleaned.append(entry)

    return cleaned, changes


def clean_casts_directory(
    casts_dir: Path,
    *,
    apply: bool = False,
    voices_meta: Path | None = None,
) -> dict[Path, list[str]]:
    """Scan ``book_*.json`` in ``casts_dir`` and optionally rewrite them."""
    voice_map = _load_voice_map(voices_meta)
    report: dict[Path, list[str]] = {}
    if not casts_dir.is_dir():
        return report

    for path in sorted(casts_dir.glob("book_*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        is_wrapped = isinstance(payload, dict)
        raw_entries = (
            payload.get("cast") or payload.get("entries") or []
            if is_wrapped
            else payload
        )
        if not isinstance(raw_entries, list):
            continue

        cleaned, changes = clean_cast_entries(raw_entries, voice_map=voice_map)
        if not changes:
            continue
        report[path] = changes
        if apply:
            backup_path = path.with_name(f"{path.name}.bak")
            shutil.copy2(path, backup_path)
            if is_wrapped:
                updated_payload = dict(payload)
                key = "cast" if "cast" in updated_payload else "entries"
                updated_payload[key] = cleaned
            else:
                updated_payload = cleaned
            CastStore._atomic_write_json(path, updated_payload)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean dirty cast entries and gender/voice conflicts in book_*.json."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying files (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Apply changes in place with a .bak backup.",
    )
    parser.add_argument(
        "--casts-dir",
        type=Path,
        default=_STUDIO_ROOT / "data" / "casts",
        help="Directory containing book_*.json cast files.",
    )
    parser.add_argument(
        "--voices-meta",
        type=Path,
        default=None,
        help="Optional path to voices catalog_meta.json for accurate gender/type checks.",
    )
    args = parser.parse_args(argv)

    apply_changes = bool(args.apply)
    report = clean_casts_directory(
        args.casts_dir,
        apply=apply_changes,
        voices_meta=args.voices_meta,
    )
    if not report:
        print(f"No dirty entries found under {args.casts_dir}")
        return 0

    mode_label = "APPLIED" if apply_changes else "DRY-RUN"
    for path, changes in report.items():
        print(f"[{mode_label}] {path}: {len(changes)} change(s)")
        for change in changes:
            print(f"  - {change}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
