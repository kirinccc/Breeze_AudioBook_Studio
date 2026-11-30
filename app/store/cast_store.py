"""Filesystem cast and pronunciation store for the Stage 3 studio pipeline.

Layout::

    <data_dir>/casts/book_{bookHash}.json            (list[CastEntry])
    <data_dir>/casts/pronunciation_{bookHash}.json   (dict[str, str])

Every book hash is validated before it is used as a path component, so a
malicious payload can never escape ``casts``.  JSON files are written
atomically (temp file + ``os.replace``).
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import AbstractSet, Any

from ..schemas import CastEntry
from .pack_store import PackStore

CASTS_DIRNAME = "casts"
NARRATOR = "旁白"

# Legacy snake_case spellings that may appear in older JSON payloads.
_LEGACY_KEYS = {
    "voice_name": "voiceName",
    "locked_by_user": "lockedByUser",
    "line_count": "lineCount",
    "last_seen_chapter_index": "lastSeenChapterIndex",
    "age_group": "ageGroup",
}


# ---------------------------------------------------------------------------
# Small coercion helpers
# ---------------------------------------------------------------------------
def _attr(value: Any, *names: str) -> Any:
    """Read the first present attribute/key from an object or mapping."""
    if value is None:
        return None
    if isinstance(value, Mapping):
        for name in names:
            if name in value and value[name] is not None:
                return value[name]
        return None
    for name in names:
        try:
            found = getattr(value, name)
        except AttributeError:
            continue
        if found is not None:
            return found
    return None


def _entry_from(raw: CastEntry | Mapping[str, Any]) -> CastEntry:
    """Coerce a model or legacy mapping into a fresh :class:`CastEntry`."""
    if isinstance(raw, CastEntry):
        return raw.model_copy(deep=True)
    if not isinstance(raw, Mapping):
        raise TypeError(f"Unsupported cast entry: {type(raw)!r}")
    values: dict[str, Any] = {}
    for key, value in raw.items():
        target = _LEGACY_KEYS.get(str(key), str(key))
        if target not in values:
            values[target] = value
    return CastEntry.model_validate(values)


def _entry_names(entry: CastEntry) -> set[str]:
    return {
        name
        for name in [entry.name, *entry.aliases]
        if isinstance(name, str) and name
    }


def _find_match(entries: Sequence[CastEntry], candidate: CastEntry) -> int:
    """Return the index of an entry sharing a name/alias with ``candidate``."""
    candidate_names = _entry_names(candidate)
    for index, entry in enumerate(entries):
        if entry.name == candidate.name:
            return index
        if candidate_names & _entry_names(entry):
            return index
    return -1


def _voice_needs_reset(
    voice_id: str, valid_voice_ids: AbstractSet[str] | None
) -> bool:
    """Whether a locked voice id is no longer offered by the server.

    ``None`` (and an empty set, i.e. an unavailable catalog) means the caller
    cannot validate voice ids, so locks are kept untouched.
    """
    if not valid_voice_ids:
        return False
    return voice_id not in valid_voice_ids


def _sanitize_locked(
    entry: CastEntry, valid_voice_ids: AbstractSet[str] | None
) -> CastEntry:
    """Safely downgrade a lock that points at an upstream-invalid voice."""
    if entry.lockedByUser and _voice_needs_reset(entry.voice_id, valid_voice_ids):
        entry = entry.model_copy(deep=True)
        entry.lockedByUser = False
        entry.voice_id = ""
        entry.voiceName = ""
    return entry


def _merge_aliases(current: CastEntry, incoming: CastEntry) -> list[str]:
    aliases: list[str] = []
    seen: set[str] = set()
    for candidate in [*current.aliases, incoming.name, *incoming.aliases]:
        clean = str(candidate or "").strip()
        if not clean or clean == current.name or clean in seen:
            continue
        seen.add(clean)
        aliases.append(clean)
    return aliases


def _merge_pair(
    current: CastEntry,
    incoming: CastEntry,
    valid_voice_ids: AbstractSet[str] | None,
) -> CastEntry:
    """Merge ``incoming`` into ``current`` while protecting user locks."""
    gender_corrected = (
        incoming.gender in {"M", "F"} and incoming.gender != current.gender
    )
    progressed = incoming.lineCount > current.lineCount
    established_unlocked = (
        not incoming.lockedByUser
        and not current.lockedByUser
        and bool(current.voice_id)
    )

    if incoming.lockedByUser:
        locked_by_user = True
        voice_id = incoming.voice_id
        voice_name = incoming.voiceName
    elif current.lockedByUser:
        locked_by_user = True
        voice_id = current.voice_id
        voice_name = current.voiceName
    else:
        locked_by_user = False
        if current.voice_id:
            # Keep an already-established unlocked voice unless this snapshot
            # carries a correction or newer progress.
            if (gender_corrected or progressed) and incoming.voice_id:
                voice_id = incoming.voice_id
                voice_name = incoming.voiceName
            else:
                voice_id = current.voice_id
                voice_name = current.voiceName
        else:
            voice_id = incoming.voice_id or current.voice_id
            voice_name = incoming.voiceName or current.voiceName

    if locked_by_user and _voice_needs_reset(voice_id, valid_voice_ids):
        locked_by_user = False
        voice_id = ""
        voice_name = ""

    if established_unlocked:
        if current.gender in {"", "U"} and incoming.gender in {"M", "F"}:
            gender = incoming.gender
        elif gender_corrected and (
            progressed or incoming.lineCount >= current.lineCount
        ):
            gender = incoming.gender
        else:
            gender = current.gender
    else:
        gender = (
            incoming.gender if incoming.gender not in {"", "U"} else current.gender
        )
    age_group = (
        incoming.ageGroup
        if incoming.ageGroup not in {"", "U", "adult"}
        or current.ageGroup in {"", "U"}
        else current.ageGroup
    )

    values = current.model_dump()
    for key, value in incoming.model_dump().items():
        if key not in CastEntry.model_fields:
            values[key] = value
    values.update(
        name=current.name,
        gender=gender or "U",
        ageGroup=age_group or "adult",
        persona=incoming.persona or current.persona,
        voice_id=voice_id,
        voiceName=voice_name,
        lockedByUser=locked_by_user,
        lineCount=max(current.lineCount, incoming.lineCount),
        lastSeenChapterIndex=max(
            current.lastSeenChapterIndex, incoming.lastSeenChapterIndex
        ),
        aliases=_merge_aliases(current, incoming),
    )
    return CastEntry.model_validate(values)


def _span_speaker(span: Any) -> str:
    return str(_attr(span, "speaker", "name") or "").strip()


def _span_is_dialogue(span: Any) -> bool:
    value = _attr(span, "is_dialogue", "isDialogue")
    if value is None:
        return True
    return bool(value)


class CastStore:
    """Persistent per-book cast and pronunciation map."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.casts_dir = self.data_dir / CASTS_DIRNAME
        self.casts_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    # -- validation -----------------------------------------------------
    @staticmethod
    def validate_book_hash(book_hash: str) -> str:
        """Reject path traversal exactly like :class:`PackStore`."""
        return PackStore.validate_book_hash(book_hash)

    # -- paths ----------------------------------------------------------
    def cast_path(self, book_hash: str) -> Path:
        return self.casts_dir / f"book_{self.validate_book_hash(book_hash)}.json"

    def pronunciation_path(self, book_hash: str) -> Path:
        return (
            self.casts_dir
            / f"pronunciation_{self.validate_book_hash(book_hash)}.json"
        )

    # -- JSON helpers ---------------------------------------------------
    @staticmethod
    def _atomic_write_json(path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    @staticmethod
    def _read_json(path: Path) -> Any:
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    # -- cast -----------------------------------------------------------
    def load_cast(self, book_hash: str) -> list[CastEntry]:
        payload = self._read_json(self.cast_path(book_hash))
        if isinstance(payload, Mapping):
            payload = payload.get("cast") or payload.get("entries") or []
        if not isinstance(payload, list):
            return []
        entries: list[CastEntry] = []
        for item in payload:
            try:
                entry = _entry_from(item)
            except (TypeError, ValueError):
                continue
            if entry.name:
                entries.append(entry)
        return entries

    def save_cast(
        self,
        book_hash: str,
        entries: Sequence[CastEntry | Mapping[str, Any]],
    ) -> list[CastEntry]:
        normalized = [_entry_from(entry) for entry in entries]
        payload = [entry.model_dump() for entry in normalized]
        with self._lock:
            self._atomic_write_json(self.cast_path(book_hash), payload)
        return normalized

    def merge_cast(
        self,
        book_hash: str,
        incoming: Sequence[CastEntry | Mapping[str, Any]],
        *,
        valid_voice_ids: AbstractSet[str] | None = None,
        persist: bool = True,
    ) -> list[CastEntry]:
        """Merge ``incoming`` entries by name/alias into the stored cast.

        A lock whose voice id is missing from a non-empty ``valid_voice_ids``
        is safely downgraded instead of raising.
        """
        book_hash = self.validate_book_hash(book_hash)
        with self._lock:
            merged = self.load_cast(book_hash)
            for raw in incoming or []:
                candidate = _entry_from(raw)
                candidate.name = candidate.name.strip()
                if not candidate.name:
                    continue
                index = _find_match(merged, candidate)
                if index < 0:
                    merged.append(candidate)
                else:
                    merged[index] = _merge_pair(
                        merged[index], candidate, valid_voice_ids
                    )
            merged = [
                _sanitize_locked(entry, valid_voice_ids) for entry in merged
            ]
            if persist:
                self.save_cast(book_hash, merged)
            return merged

    def select_active_cast(
        self,
        entries: Sequence[CastEntry],
        chapter_index: int,
        body_text: str = "",
        recent_chapters: int = 5,
    ) -> list[CastEntry]:
        """Return locked, recently seen or explicitly mentioned characters."""
        text = body_text or ""
        active: list[CastEntry] = []
        for entry in entries:
            if entry.lockedByUser:
                active.append(entry)
                continue
            if (
                entry.lastSeenChapterIndex >= 0
                and chapter_index - entry.lastSeenChapterIndex <= recent_chapters
            ):
                active.append(entry)
                continue
            if entry.name and entry.name in text:
                active.append(entry)
                continue
            if any(alias and alias in text for alias in entry.aliases):
                active.append(entry)
        return active

    def update_after_chapter(
        self,
        book_hash: str,
        chapter_index: int,
        spans: Sequence[Any],
        *,
        valid_voice_ids: AbstractSet[str] | None = None,
    ) -> list[CastEntry]:
        """Count dialogue lines per speaker and refresh cast statistics."""
        book_hash = self.validate_book_hash(book_hash)
        counts: dict[str, int] = {}
        for span in spans or []:
            if not _span_is_dialogue(span):
                continue
            speaker = _span_speaker(span)
            if not speaker or speaker == NARRATOR:
                continue
            counts[speaker] = counts.get(speaker, 0) + 1

        with self._lock:
            entries = self.load_cast(book_hash)
            for speaker, count in counts.items():
                index = _find_match(entries, CastEntry(name=speaker))
                if index < 0:
                    entries.append(
                        CastEntry(
                            name=speaker,
                            lineCount=count,
                            lastSeenChapterIndex=chapter_index,
                        )
                    )
                else:
                    entry = entries[index]
                    entry.lineCount += count
                    entry.lastSeenChapterIndex = max(
                        entry.lastSeenChapterIndex, chapter_index
                    )
            entries = [
                _sanitize_locked(entry, valid_voice_ids) for entry in entries
            ]
            self.save_cast(book_hash, entries)
            return entries

    def merge_alias(
        self, book_hash: str, primary_name: str, alias_name: str
    ) -> list[CastEntry]:
        """Fold the ``alias_name`` entry into ``primary_name``."""
        book_hash = self.validate_book_hash(book_hash)
        primary_name = str(primary_name or "").strip()
        alias_name = str(alias_name or "").strip()
        with self._lock:
            entries = self.load_cast(book_hash)
            if not primary_name or not alias_name:
                return entries
            primary_index = _find_match(entries, CastEntry(name=primary_name))
            if primary_index < 0:
                return entries
            primary = entries[primary_index]
            if alias_name == primary.name:
                return entries

            aliases = list(primary.aliases)
            if alias_name not in aliases:
                aliases.append(alias_name)

            alias_index = next(
                (
                    index
                    for index, entry in enumerate(entries)
                    if index != primary_index and entry.name == alias_name
                ),
                -1,
            )
            if alias_index >= 0:
                alias_entry = entries[alias_index]
                primary.lineCount += alias_entry.lineCount
                primary.lastSeenChapterIndex = max(
                    primary.lastSeenChapterIndex,
                    alias_entry.lastSeenChapterIndex,
                )
                for alias in alias_entry.aliases:
                    clean = str(alias or "").strip()
                    if clean and clean != primary.name and clean not in aliases:
                        aliases.append(clean)
                entries.pop(alias_index)

            primary.aliases = aliases
            self.save_cast(book_hash, entries)
            return entries

    def reset_unlocked_voices(self, book_hash: str) -> list[CastEntry]:
        """Drop placeholder roles and clear voices of every unlocked entry."""
        book_hash = self.validate_book_hash(book_hash)
        with self._lock:
            entries = self.load_cast(book_hash)
            updated = [
                entry
                for entry in entries
                if entry.lockedByUser
                or entry.name not in {"人物对白", "旁白", "未知", "对白"}
            ]
            for entry in updated:
                if not entry.lockedByUser:
                    entry.voice_id = ""
                    entry.voiceName = ""
            self.save_cast(book_hash, updated)
            return updated

    # -- pronunciation --------------------------------------------------
    def load_pronunciation(self, book_hash: str) -> dict[str, str]:
        payload = self._read_json(self.pronunciation_path(book_hash))
        if not isinstance(payload, Mapping):
            return {}
        result: dict[str, str] = {}
        for key, value in payload.items():
            if key is None:
                continue
            result[str(key)] = "" if value is None else str(value)
        return result

    def save_pronunciation(
        self, book_hash: str, mapping: Mapping[str, str]
    ) -> dict[str, str]:
        normalized = {
            str(key): ("" if value is None else str(value))
            for key, value in mapping.items()
            if key is not None
        }
        with self._lock:
            self._atomic_write_json(
                self.pronunciation_path(book_hash), normalized
            )
        return normalized


__all__ = ["CASTS_DIRNAME", "CastStore", "NARRATOR"]
