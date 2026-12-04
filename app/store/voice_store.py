"""Persistent voice catalog and voice-design preview storage."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..schemas import VoiceProfile

CATALOG_FILENAME = "catalog_meta.json"

_PREVIEW_RE = re.compile(r"^preview_[0-9a-f]{12}$")
_SAFE_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_CHINESE_SEARCH_ALIASES = {
    "普通话",
    "中文",
    "汉语",
    "国语",
    "中文语音",
    "chinese",
    "mandarin",
    "zh",
    "zh-cn",
    "zh_cn",
    "cmn",
}


def _as_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _normalise_tags(value: Any) -> list[str]:
    """Return a de-duplicated, whitespace-trimmed tag list preserving order."""
    if isinstance(value, (list, tuple)):
        raw_tags = value
    elif isinstance(value, str) and value.strip():
        raw_tags = [value]
    else:
        return []
    tags: list[str] = []
    seen: set[str] = set()
    for tag in raw_tags:
        text = _as_text(tag)
        if text and text not in seen:
            seen.add(text)
            tags.append(text)
    return tags


def _normalise_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"true", "1", "yes", "y", "是"}


def _normalise_narrator(value: Any) -> bool:
    return _normalise_bool(value)


def _valid_default_cfg(value: Any) -> float | None:
    """Return a legal guidance scale, or ``None`` when absent/out of range."""
    if value is None or isinstance(value, bool):
        return None
    try:
        cfg = float(value)
    except (TypeError, ValueError):
        return None
    return cfg if 1.0 <= cfg <= 4.5 else None


def _matches_search(entry: dict[str, Any], search: str) -> bool:
    needle = search.strip().lower()
    if not needle:
        return True
    haystack = " ".join(
        _as_text(entry.get(key))
        for key in (
            "voice_id",
            "name",
            "description",
            "voice_type",
            "language",
            "language_code",
            "tags",
            "gender",
            "age",
        )
    ).lower()
    if needle in haystack:
        return True
    if needle in _CHINESE_SEARCH_ALIASES:
        language = _as_text(entry.get("language") or entry.get("language_code")).lower()
        if language.startswith("zh") or language in {"chinese", "mandarin", "cmn"}:
            return True
        # Local catalog voices are Chinese by default; system voices with no
        # language metadata are not assumed to be Chinese.
        return _as_text(entry.get("voice_type"), "personal").lower() == "personal"
    tokens = [token for token in re.split(r"[\s,;/|]+", needle) if token]
    return any(token in haystack for token in tokens)


class VoiceStore:
    """Manage ``catalog_meta.json`` and temporary design previews."""

    def __init__(self, voices_dir: Path | str, seed_wavs_dir: Path | str) -> None:
        self.voices_dir = Path(voices_dir)
        self.seed_wavs_dir = Path(seed_wavs_dir)
        self._lock = threading.RLock()

    def update_dirs(
        self, voices_dir: Path | str, seed_wavs_dir: Path | str
    ) -> None:
        """Hot-update voice and seed WAV directories after config changes."""
        with self._lock:
            self.voices_dir = Path(voices_dir)
            self.seed_wavs_dir = Path(seed_wavs_dir)

    # -- catalog --------------------------------------------------------
    @property
    def catalog_path(self) -> Path:
        return self.voices_dir / CATALOG_FILENAME

    @property
    def samples_dir(self) -> Path:
        return self.voices_dir / "samples"

    def sample_opus_path(self, voice_id: str) -> Path:
        if not self.is_safe_voice_id(voice_id):
            raise ValueError("Invalid voice_id")
        return self.samples_dir / f"{voice_id}.opus"

    def has_sample(self, voice_id: str) -> bool:
        if not self.is_safe_voice_id(voice_id):
            return False
        return self.sample_opus_path(voice_id).is_file()

    def write_sample_opus(self, voice_id: str, opus_bytes: bytes) -> Path:
        path = self.sample_opus_path(voice_id)
        self._atomic_write_bytes(path, opus_bytes)
        return path

    def delete_sample_opus(self, voice_id: str) -> bool:
        if not self.is_safe_voice_id(voice_id):
            return False
        path = self.sample_opus_path(voice_id)
        if not path.is_file():
            return False
        try:
            path.unlink()
        except OSError:
            return False
        return True

    def load_catalog(self) -> list[dict[str, Any]]:
        """Read catalog entries, tolerating a missing or malformed file."""
        path = self.catalog_path
        if not path.is_file():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if isinstance(payload, dict):
            entries = payload.get("voices", [])
        else:
            entries = payload
        if not isinstance(entries, list):
            return []
        return [dict(entry) for entry in entries if isinstance(entry, dict)]

    def save_catalog(self, entries: list[dict[str, Any]]) -> None:
        payload = {"voices": entries}
        self._atomic_write_text(
            self.catalog_path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )

    def save_voice_metadata(
        self,
        voice_id: str,
        name: str,
        description: str = "",
        voice_type: str = "personal",
        *,
        tags: list[str] | None = None,
        is_narrator: bool | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Insert or update a voice entry in ``catalog_meta.json``."""
        voice_id = _as_text(voice_id)
        if not voice_id:
            raise ValueError("voice_id must not be empty")
        name = _as_text(name, voice_id)
        with self._lock:
            entries = self.load_catalog()
            updated: dict[str, Any] = {
                "voice_id": voice_id,
                "name": name,
                "description": description or "",
                "voice_type": voice_type or "personal",
            }
            updated.update({key: value for key, value in extra.items() if value is not None})
            if tags is not None:
                updated["tags"] = _normalise_tags(tags)
            if is_narrator is not None:
                updated["is_narrator"] = _normalise_narrator(is_narrator)
            for index, entry in enumerate(entries):
                if _as_text(entry.get("voice_id")) == voice_id:
                    merged = dict(entry)
                    merged.update(updated)
                    entries[index] = merged
                    break
            else:
                entries.append(updated)
            self.save_catalog(entries)
            return updated

    def get_voice(self, voice_id: str) -> dict[str, Any] | None:
        target = _as_text(voice_id)
        for entry in self.load_catalog():
            if _as_text(entry.get("voice_id")) == target:
                return entry
        return None

    def delete_voice(self, voice_id: str) -> bool:
        """Remove a catalog entry and its saved voice files, if any."""
        if not self.is_safe_voice_id(voice_id):
            raise ValueError("Invalid voice_id")
        removed = False
        with self._lock:
            entries = self.load_catalog()
            kept = [
                entry for entry in entries if entry.get("voice_id") != voice_id
            ]
            if len(kept) != len(entries):
                self.save_catalog(kept)
                removed = True
            for path in (
                self.voices_dir / f"{voice_id}.breeze",
                self.voices_dir / f"{voice_id}.wav",
                self.sample_opus_path(voice_id),
            ):
                if not path.is_file():
                    continue
                try:
                    path.unlink()
                except OSError:
                    continue
                removed = True
        return removed

    def update_voice_metadata(
        self, voice_id: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Apply an allow-listed metadata patch to an existing catalog voice."""
        target = _as_text(voice_id)
        allowed = {
            "name",
            "description",
            "gender",
            "age",
            "language",
            "category",
            "source",
            "tags",
            "is_narrator",
            "favorite",
            "default_cfg",
            "sample_text",
        }
        with self._lock:
            entries = self.load_catalog()
            for index, entry in enumerate(entries):
                if _as_text(entry.get("voice_id")) != target:
                    continue
                updated = dict(entry)
                for key, value in (updates or {}).items():
                    if key not in allowed:
                        continue
                    if key == "gender":
                        gender = _as_text(value).upper()
                        if gender not in {"M", "F", "U"}:
                            raise ValueError("Invalid gender")
                        updated["gender"] = gender
                    elif key == "tags":
                        updated["tags"] = _normalise_tags(value)
                    elif key == "is_narrator":
                        updated["is_narrator"] = _normalise_narrator(value)
                    elif key == "favorite":
                        updated["favorite"] = _normalise_bool(value)
                    elif key == "default_cfg":
                        if value is None:
                            updated["default_cfg"] = None
                        else:
                            cfg = _valid_default_cfg(value)
                            if cfg is None:
                                raise ValueError(
                                    "default_cfg must be between 1.0 and 4.5"
                                )
                            updated["default_cfg"] = cfg
                    else:
                        updated[key] = _as_text(value)
                entries[index] = updated
                self.save_catalog(entries)
                return dict(updated)
        return None

    # -- merging --------------------------------------------------------
    def merge_with_server_voices(
        self,
        server_voices: list[dict[str, Any]],
        *,
        search: str | None = None,
        voice_type: str | None = None,
        page_size: int | None = None,
    ) -> list[VoiceProfile]:
        """Combine catalog metadata (authoritative) with upstream voices."""
        merged: dict[str, dict[str, Any]] = {}

        for entry in self.load_catalog():
            voice_id = _as_text(entry.get("voice_id"))
            if not voice_id:
                continue
            merged[voice_id] = dict(entry)

        for raw in server_voices or []:
            if not isinstance(raw, dict):
                continue
            voice_id = _as_text(
                raw.get("voice_id") or raw.get("id") or raw.get("name")
            )
            if not voice_id:
                continue
            server_entry = dict(raw)
            server_entry["voice_id"] = voice_id
            if voice_id in merged:
                current = merged[voice_id]
                for key, value in server_entry.items():
                    if key not in current or current[key] in (None, ""):
                        current[key] = value
            else:
                server_entry.setdefault("name", voice_id)
                server_entry.setdefault("description", "")
                server_entry.setdefault("voice_type", "personal")
                merged[voice_id] = server_entry

        wanted_type = (voice_type or "").strip().lower()
        profiles: list[VoiceProfile] = []
        for entry in merged.values():
            entry_type = _as_text(entry.get("voice_type"), "personal").lower()
            if wanted_type and wanted_type not in {"all", "*"} and entry_type != wanted_type:
                continue
            if search and not _matches_search(entry, search):
                continue
            preview_url = entry.get("preview_url")
            tags = _normalise_tags(entry.get("tags"))
            is_narrator = _normalise_narrator(entry.get("is_narrator"))
            voice_id_text = _as_text(entry.get("voice_id"))
            profiles.append(
                VoiceProfile(
                    voice_id=voice_id_text,
                    name=_as_text(entry.get("name"), voice_id_text),
                    description=_as_text(entry.get("description")),
                    voice_type=_as_text(entry.get("voice_type"), "personal"),
                    preview_url=preview_url if isinstance(preview_url, str) and preview_url else None,
                    gender=_as_text(entry.get("gender"), "U"),
                    age=_as_text(
                        entry.get("age")
                        or entry.get("ageGroup")
                        or entry.get("age_group")
                    ),
                    tags=tags,
                    is_narrator=is_narrator,
                    language=_as_text(entry.get("language"), "zh"),
                    category=_as_text(entry.get("category"))
                    or ("narrator" if is_narrator else "character"),
                    source=_as_text(entry.get("source"), "custom"),
                    favorite=_normalise_bool(entry.get("favorite")),
                    default_cfg=_valid_default_cfg(entry.get("default_cfg")),
                    sample_text=_as_text(entry.get("sample_text")),
                    has_sample=self.has_sample(voice_id_text),
                )
            )

        if page_size is not None:
            try:
                limit = max(int(page_size), 0)
            except (TypeError, ValueError):
                limit = 0
            profiles = profiles[:limit]
        return profiles

    # -- design previews ------------------------------------------------
    @staticmethod
    def is_valid_preview_id(generated_id: str) -> bool:
        return bool(_PREVIEW_RE.fullmatch(generated_id or ""))

    def preview_wav_path(self, generated_id: str) -> Path:
        self._require_preview_id(generated_id)
        return self.seed_wavs_dir / f"{generated_id}.wav"

    def preview_json_path(self, generated_id: str) -> Path:
        self._require_preview_id(generated_id)
        return self.seed_wavs_dir / f"{generated_id}.json"

    def create_preview(
        self,
        wav_bytes: bytes,
        transcript: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Persist a preview WAV + transcript and return its safe id."""
        generated_id = f"preview_{secrets.token_hex(6)}"
        info = {
            "preview_id": generated_id,
            "transcript": transcript or "",
            "metadata": metadata or {},
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._atomic_write_bytes(self.preview_wav_path(generated_id), wav_bytes)
            self._atomic_write_text(
                self.preview_json_path(generated_id),
                json.dumps(info, ensure_ascii=False, indent=2) + "\n",
            )
        return generated_id

    def read_preview(self, generated_id: str) -> tuple[bytes, dict[str, Any]]:
        """Return ``(wav_bytes, metadata)`` for a generated preview id."""
        self._require_preview_id(generated_id)
        wav_path = self.preview_wav_path(generated_id)
        info_path = self.preview_json_path(generated_id)
        wav_bytes = wav_path.read_bytes()
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
        if not isinstance(info, dict):
            info = {}
        info.setdefault("preview_id", generated_id)
        info.setdefault("transcript", "")
        return wav_bytes, info

    def delete_preview(self, generated_id: str) -> None:
        self._require_preview_id(generated_id)
        for path in (self.preview_wav_path(generated_id), self.preview_json_path(generated_id)):
            with contextlib.suppress(OSError):
                path.unlink()

    @staticmethod
    def generate_char_voice_id() -> str:
        """Generate a path-safe saved-voice id such as ``char_1a2b3c4d``."""
        return f"char_{secrets.token_hex(4)}"

    @staticmethod
    def is_safe_voice_id(voice_id: str) -> bool:
        return bool(_SAFE_VOICE_ID_RE.fullmatch(voice_id or ""))

    def _require_preview_id(self, generated_id: str) -> None:
        if not self.is_valid_preview_id(generated_id):
            raise ValueError("Invalid preview id")

    # -- atomic writes --------------------------------------------------
    def _atomic_write_bytes(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    def _atomic_write_text(self, path: Path, text: str) -> None:
        self._atomic_write_bytes(path, text.encode("utf-8"))


__all__ = ["CATALOG_FILENAME", "VoiceStore"]
