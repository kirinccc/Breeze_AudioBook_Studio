"""Persistent voice catalog and voice-design preview storage."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import secrets
import tempfile
import threading
from collections import Counter
from collections.abc import Mapping, Sequence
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

# Controlled vocabularies for the multidimensional voice tags.  The legacy
# ``tags`` field is free-form, so inference maps known genre aliases onto the
# canonical genre values instead of polluting facets with near-duplicates.
TIMBRE_VOCAB: tuple[str, ...] = (
    "低沉",
    "清亮",
    "沙哑",
    "软糯",
    "磁性",
    "气声",
    "播音腔",
    "清脆",
    "温厚",
    "细腻",
    "醇厚",
    "清冽",
    "甜美",
    "干脆",
    "饱满",
    "奶气",
    "圆润",
    "厚实",
    "清越",
)

PERSONA_VOCAB: tuple[str, ...] = (
    "清冷",
    "温润",
    "桀骜",
    "阴柔",
    "威严",
    "憨厚",
    "飒爽",
    "妖媚",
    "活泼",
    "沉稳",
    "冷峻",
    "克制",
    "疏离",
    "温柔",
    "俏皮",
    "沧桑",
    "霸气",
    "稳重",
    "开朗",
    "儒雅",
    "娇俏",
    "孤傲",
    "元气",
)

GENRE_VOCAB: tuple[str, ...] = (
    "古风",
    "都市",
    "悬疑",
    "轻小说",
    "科幻",
    "历史",
    "通用",
)

GENRE_ALIASES: dict[str, str] = {
    "仙侠": "古风",
    "玄幻": "古风",
    "武侠": "古风",
    "古代": "古风",
    "古装": "古风",
    "现代": "都市",
    "言情": "都市",
    "校园": "都市",
    "职场": "都市",
    "推理": "悬疑",
    "灵异": "悬疑",
    "惊悚": "悬疑",
    "二次元": "轻小说",
    "动漫": "轻小说",
}

_FACET_KEYS = ("gender", "age", "genres", "timbre_tags", "persona_tags", "pack_name")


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


def _infer_vocab_values(
    tags: Sequence[str],
    vocab: Sequence[str],
    aliases: Mapping[str, str] | None = None,
) -> list[str]:
    """Match controlled vocabulary terms (and aliases) inside free-form tags."""
    haystack = " ".join(tags)
    if not haystack:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for term in vocab:
        if term in haystack and term not in seen:
            seen.add(term)
            found.append(term)
    for alias, canonical in (aliases or {}).items():
        if alias in vocab or canonical in seen:
            continue
        if alias in haystack:
            seen.add(canonical)
            found.append(canonical)
    return found


def _infer_legacy_multidim_tags(
    tags: Any,
    timbre_tags: Any,
    persona_tags: Any,
    genres: Any,
) -> tuple[list[str], list[str], list[str]]:
    """Fill empty multidimensional fields from legacy ``tags`` (read-only)."""
    tag_list = _normalise_tags(tags)
    timbre = _normalise_tags(timbre_tags)
    persona = _normalise_tags(persona_tags)
    genre_list = _normalise_tags(genres)
    if not timbre:
        timbre = _infer_vocab_values(tag_list, TIMBRE_VOCAB)
    if not persona:
        persona = _infer_vocab_values(tag_list, PERSONA_VOCAB)
    if not genre_list:
        genre_list = _infer_vocab_values(tag_list, GENRE_VOCAB, GENRE_ALIASES)
    return timbre, persona, genre_list


def _normalise_base_cps(value: Any) -> float | None:
    """Return a rounded positive characters-per-second value, else ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        cps = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cps) or cps <= 0:
        return None
    return round(cps, 2)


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
    tags = _normalise_tags(entry.get("tags"))
    timbre_tags, persona_tags, genres = _infer_legacy_multidim_tags(
        tags,
        entry.get("timbre_tags"),
        entry.get("persona_tags"),
        entry.get("genres"),
    )
    haystack = " ".join(
        [
            *(
                _as_text(entry.get(key))
                for key in (
                    "voice_id",
                    "name",
                    "description",
                    "voice_type",
                    "language",
                    "language_code",
                    "gender",
                    "age",
                )
            ),
            " ".join(tags),
            " ".join(timbre_tags),
            " ".join(persona_tags),
            " ".join(genres),
            _as_text(entry.get("pack_name")),
        ]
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
            updated.update(
                {
                    key: value
                    for key, value in extra.items()
                    if value is not None
                    and key
                    not in {"timbre_tags", "persona_tags", "genres", "base_cps", "pack_name"}
                }
            )
            if "archived" in extra and extra["archived"] is not None:
                updated["archived"] = _normalise_bool(extra["archived"])
            for key in (
                "registry_version",
                "registry_source",
                "breeze_sha256",
                "origin_type",
            ):
                if key in extra and extra[key] is not None:
                    updated[key] = _as_text(extra[key])
            if tags is not None:
                updated["tags"] = _normalise_tags(tags)
            if is_narrator is not None:
                updated["is_narrator"] = _normalise_narrator(is_narrator)
            for key in ("timbre_tags", "persona_tags", "genres"):
                if key in extra:
                    updated[key] = _normalise_tags(extra[key])
            if "base_cps" in extra:
                updated["base_cps"] = _normalise_base_cps(extra["base_cps"])
            if "pack_name" in extra:
                updated["pack_name"] = _as_text(extra["pack_name"])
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
            "timbre_tags",
            "persona_tags",
            "genres",
            "base_cps",
            "pack_name",
            "is_narrator",
            "favorite",
            "default_cfg",
            "sample_text",
            "archived",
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
                    elif key in {"timbre_tags", "persona_tags", "genres"}:
                        updated[key] = _normalise_tags(value)
                    elif key == "base_cps":
                        if value is None:
                            updated["base_cps"] = None
                        else:
                            cps = _normalise_base_cps(value)
                            if cps is None:
                                raise ValueError(
                                    "base_cps must be a positive number"
                                )
                            updated["base_cps"] = cps
                    elif key == "pack_name":
                        updated["pack_name"] = _as_text(value)
                    elif key == "is_narrator":
                        updated["is_narrator"] = _normalise_narrator(value)
                    elif key == "favorite":
                        updated["favorite"] = _normalise_bool(value)
                    elif key == "archived":
                        updated["archived"] = _normalise_bool(value)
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

    def set_archived(
        self, voice_ids: Sequence[str], archived: bool
    ) -> list[str]:
        """Toggle ``archived`` for existing catalog voices.

        Archiving only hides entries from the default catalog view; the
        ``.breeze`` / ``.opus`` / ``.wav`` files are never deleted.
        """
        flag = _normalise_bool(archived)
        wanted: list[str] = []
        seen: set[str] = set()
        for raw in voice_ids or []:
            voice_id = _as_text(raw)
            if voice_id and voice_id not in seen:
                seen.add(voice_id)
                wanted.append(voice_id)
        if not wanted:
            return []
        updated_ids: list[str] = []
        with self._lock:
            entries = self.load_catalog()
            by_id = {
                _as_text(entry.get("voice_id")): entry for entry in entries
            }
            for voice_id in wanted:
                entry = by_id.get(voice_id)
                if entry is None:
                    continue
                entry["archived"] = flag
                updated_ids.append(voice_id)
            if updated_ids:
                self.save_catalog(entries)
        return updated_ids

    # -- merging --------------------------------------------------------
    def merge_with_server_voices(
        self,
        server_voices: list[dict[str, Any]],
        *,
        search: str | None = None,
        voice_type: str | None = None,
        page_size: int | None = None,
        include_archived: bool = False,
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
            if not include_archived and _normalise_bool(entry.get("archived")):
                continue
            entry_type = _as_text(entry.get("voice_type"), "personal").lower()
            if wanted_type and wanted_type not in {"all", "*"} and entry_type != wanted_type:
                continue
            if search and not _matches_search(entry, search):
                continue
            preview_url = entry.get("preview_url")
            tags = _normalise_tags(entry.get("tags"))
            timbre_tags, persona_tags, genres = _infer_legacy_multidim_tags(
                tags,
                entry.get("timbre_tags"),
                entry.get("persona_tags"),
                entry.get("genres"),
            )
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
                    timbre_tags=timbre_tags,
                    persona_tags=persona_tags,
                    genres=genres,
                    base_cps=_normalise_base_cps(entry.get("base_cps")),
                    pack_name=_as_text(entry.get("pack_name")),
                    archived=_normalise_bool(entry.get("archived")),
                    registry_version=_as_text(entry.get("registry_version")),
                    registry_source=_as_text(entry.get("registry_source")),
                    breeze_sha256=_as_text(entry.get("breeze_sha256")),
                    origin_type=_as_text(entry.get("origin_type"), "custom"),
                )
            )

        if page_size is not None:
            try:
                limit = max(int(page_size), 0)
            except (TypeError, ValueError):
                limit = 0
            profiles = profiles[:limit]
        return profiles

    def get_catalog_facets(
        self,
        voices: Sequence[VoiceProfile | Mapping[str, Any]] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Count non-empty values for each catalog facet."""
        if voices is None:
            voices = self.merge_with_server_voices([])
        counters: dict[str, Counter[str]] = {
            key: Counter() for key in _FACET_KEYS
        }
        for voice in voices:
            if isinstance(voice, Mapping):
                data: Mapping[str, Any] = voice
            else:
                data = {key: getattr(voice, key, None) for key in _FACET_KEYS}
            for key in ("gender", "age", "pack_name"):
                value = _as_text(data.get(key))
                if value:
                    counters[key][value] += 1
            for key in ("genres", "timbre_tags", "persona_tags"):
                for value in _normalise_tags(data.get(key)):
                    counters[key][value] += 1
        return {
            key: [
                {"value": value, "count": count}
                for value, count in sorted(
                    counter.items(), key=lambda item: (-item[1], item[0])
                )
            ]
            for key, counter in counters.items()
        }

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
