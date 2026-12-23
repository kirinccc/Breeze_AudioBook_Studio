"""Desktop management routes for the InkPaper Studio PC shell.

The routes are private to the desktop client: they are mounted under
``/api/desktop`` and are expected to be protected by the desktop-secret
middleware in :mod:`app.main`.  Every runtime dependency is read lazily from
``request.app.state`` so configuration hot-reloads are picked up immediately.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import io
import json
import math
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import segno
from fastapi import APIRouter, Body, HTTPException, Query, Request, Response

from .config import (
    StudioConfig,
    apply_config_update,
    default_config_path,
    mask_secret,
    masked_config_dict,
    resolve_workspace_dir,
    save_config,
)
from .net_utils import detect_lan_ips
from .pipeline import director, voice_pack_importer
from .pipeline.audio_post import (
    SAMPLE_RATE,
    concatenate_pcm_with_pauses,
    encode_pcm_to_format,
    inspect_reference_audio,
    ogg_opus_duration_ms,
    pcm_duration_ms,
    pcm_to_wav_bytes,
    postprocess_pcm_to_opus,
    strip_wav_header_if_needed,
    transcode_and_trim_to_wav,
)
from .pipeline.exporter import ExportCancelledError, export_book_audio
from .pipeline.importer import parse_local_book
from .pipeline.persona_designer import (
    analyze_character_for_voice_design,
    generate_persona_voice_candidates,
)
from .pipeline.quality_gate import transcribe_wav_bytes
from .pipeline.splitter import compute_content_digest
from .pipeline.worker import StudioWorker
from .providers.base import TtsProvider
from .schemas import (
    CastEntry,
    NarratorBinding,
    SegmentRegenResponse,
    SegmentTakesResponse,
    VoiceProfile,
)
from .store.cast_store import CastStore
from .store.pack_store import ActiveChapterError, PackStore
from .store.voice_store import VoiceStore
from .task_manager import DesktopTaskManager, TaskCancelledError, TaskContext
from scripts.bake_default_voices import DEFAULT_VOICES, find_voice
from scripts.clean_dirty_casts import clean_casts_directory

_LOCAL_ENGINE_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ENGINE_ACTIONS = frozenset({"start", "stop", "restart"})
_EXPORT_FORMATS = frozenset({"mp3", "m4b"})
_QR_DARK = "#1B1B18"
_QR_LIGHT = "#FFFFFF"
_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{4,}")


# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------
def _config(state: Any) -> StudioConfig:
    return state.config


def _config_path(state: Any) -> Path:
    raw = getattr(state, "config_path", None)
    return Path(raw).expanduser() if raw else default_config_path()


def _supervisor(request: Request) -> Any:
    return getattr(request.app.state, "supervisor", None)


def _is_remote_mode(config: StudioConfig) -> bool:
    if str(config.tts_provider or "").strip().lower() != "breeze-cpp":
        return True
    host = urlparse(config.breeze_server_url or "").hostname
    return host not in _LOCAL_ENGINE_HOSTS


def _redact(text: str, *secrets_to_hide: str) -> str:
    result = str(text)
    for value in secrets_to_hide:
        if value:
            result = result.replace(value, "***")
    return _SECRET_RE.sub("***", result)


def _content_type(request: Request) -> str:
    return (request.headers.get("content-type") or "").split(";")[0].strip().lower()


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _coerce_tags(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw = list(value)
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            raw = parsed if isinstance(parsed, list) else text.split(",")
        else:
            raw = text.split(",")
    else:
        raw = []
    tags: list[str] = []
    for item in raw:
        tag = str(item or "").strip()
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


async def _request_payload(request: Request) -> dict[str, Any]:
    """Decode a JSON request body, rejecting anything that is not an object."""
    try:
        payload = await request.json()
    except Exception as exc:  # noqa: BLE001 - malformed JSON is a client error
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return payload


_DEFAULT_SAMPLE_TEXT = (
    "你好，这是一段音色试听样音，用于展示当前声音的质感与节奏。"
)
_VALID_GENDERS = frozenset({"M", "F", "U"})


def _legal_cfg(value: Any) -> float | None:
    """Return a guidance scale if it is numeric and inside ``[1.0, 4.5]``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        cfg = float(value)
    except (TypeError, ValueError):
        return None
    return cfg if 1.0 <= cfg <= 4.5 else None


def _legal_cps(value: Any) -> float | None:
    """Return a positive finite characters-per-second value, else ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        cps = float(value)
    except (TypeError, ValueError):
        return None
    return cps if math.isfinite(cps) and cps > 0 else None


def _require_cps(value: Any, *, field: str = "base_cps") -> float | None:
    """Strictly parse an optional positive CPS value, raising ``ValueError``."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a positive number")
    cps = float(value)
    if not math.isfinite(cps) or cps <= 0:
        raise ValueError(f"{field} must be a positive number")
    return cps


def _require_cfg(value: Any, *, field: str = "default_cfg") -> float | None:
    """Strictly parse a JSON guidance scale, raising ``ValueError`` if illegal."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number between 1.0 and 4.5")
    cfg = float(value)
    if not 1.0 <= cfg <= 4.5:
        raise ValueError(f"{field} must be between 1.0 and 4.5")
    return cfg


def _optional_segment_cfg(value: Any, *, field: str = "cfgScale") -> float | None:
    """Parse an optional per-segment guidance scale in ``[1.0, 3.5]``."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number between 1.0 and 3.5")
    cfg = float(value)
    if not 1.0 <= cfg <= 3.5:
        raise ValueError(f"{field} must be between 1.0 and 3.5")
    return cfg


def _can_use_batch_regen(worker: Any) -> bool:
    return (
        callable(getattr(worker, "regenerate_segments_batch", None))
        and "regenerate_segment" not in getattr(worker, "__dict__", {})
    )


def _parse_form_cfg(value: Any, *, field: str = "defaultCfg") -> float | None:
    """Parse an optional multipart/form guidance scale (strings allowed)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a number between 1.0 and 4.5")
    try:
        cfg = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be between 1.0 and 4.5") from exc
    if not 1.0 <= cfg <= 4.5:
        raise ValueError(f"{field} must be between 1.0 and 4.5")
    return cfg


_INSPECT_ID_RE = re.compile(r"^insp_[0-9a-f]{12}$")
_PLAYGROUND_MIME_TYPES = {
    "opus": "audio/ogg",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
}
_DEFAULT_PAUSE_MS = 350
_MAX_PAUSE_MS = 3000
_MAX_DIALOGUE_LINES = 30


def _optional_seconds(value: Any, field: str) -> float | None:
    """Parse an optional trim boundary (seconds) from JSON or form data."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a number")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        value = text
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a number") from exc
    if not math.isfinite(seconds):
        raise ValueError(f"{field} must be a finite number")
    return seconds


def _optional_seed(value: Any) -> int | None:
    """Parse an optional integer seed from JSON or form data."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("seed must be an integer")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError as exc:
            raise ValueError("seed must be an integer") from exc
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise ValueError("seed must be an integer")


def _playground_format(value: Any) -> str:
    """Normalise a playground output format, defaulting to Ogg/Opus."""
    fmt = _text(value, "opus").lower()
    if fmt not in _PLAYGROUND_MIME_TYPES:
        raise ValueError("format must be one of opus, mp3, wav")
    return fmt


def _optional_pause_ms(value: Any) -> int:
    """Parse a dialogue pause duration in ``[0, 3000]`` ms (default 350)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return _DEFAULT_PAUSE_MS
    if isinstance(value, bool):
        raise ValueError("pauseAfterMs must be an integer between 0 and 3000")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("pauseAfterMs must be an integer between 0 and 3000")
    try:
        pause = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "pauseAfterMs must be an integer between 0 and 3000"
        ) from exc
    if not 0 <= pause <= _MAX_PAUSE_MS:
        raise ValueError("pauseAfterMs must be between 0 and 3000")
    return pause


def _looks_like_wav(data: bytes) -> bool:
    return (
        len(data) >= 12
        and bytes(data[:4]) == b"RIFF"
        and bytes(data[8:12]) == b"WAVE"
    )


def _inspect_wav_path(voice_store: VoiceStore, inspect_id: str) -> Path:
    if not _INSPECT_ID_RE.fullmatch(inspect_id or ""):
        raise HTTPException(status_code=400, detail="Invalid inspectId")
    return voice_store.seed_wavs_dir / f"{inspect_id}.wav"


def _read_inspect_wav(voice_store: VoiceStore, inspect_id: str) -> bytes:
    path = _inspect_wav_path(voice_store, inspect_id)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Inspect audio not found")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise HTTPException(
            status_code=404, detail=f"Unable to read inspect audio: {exc}"
        ) from exc


async def _prepare_clone_audio(
    audio_bytes: bytes,
    *,
    start_sec: float | None,
    end_sec: float | None,
    config: StudioConfig,
) -> bytes:
    """Keep RIFF WAV input as-is, otherwise transcode/trim to 24 kHz WAV."""
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="WAV file is empty")
    if bool(_looks_like_wav(audio_bytes)) and start_sec is None and end_sec is None:
        return audio_bytes
    try:
        wav_bytes, _original, _trimmed = await asyncio.to_thread(
            transcode_and_trim_to_wav,
            audio_bytes,
            start_sec=start_sec,
            end_sec=end_sec,
            ffmpeg_bin=config.ffmpeg_bin,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return wav_bytes



def _voice_profile(voice_store: VoiceStore, entry: dict[str, Any]) -> VoiceProfile:
    """Build the public profile for a raw catalog/upstream entry."""
    voice_id = _text(entry.get("voice_id") or entry.get("id"))
    is_narrator = _coerce_bool(entry.get("is_narrator"))
    return VoiceProfile(
        voice_id=voice_id,
        name=_text(entry.get("name"), voice_id),
        description=_text(entry.get("description")),
        voice_type=_text(entry.get("voice_type"), "personal"),
        gender=_text(entry.get("gender"), "U"),
        age=_text(
            entry.get("age") or entry.get("ageGroup") or entry.get("age_group")
        ),
        tags=_coerce_tags(entry.get("tags")),
        is_narrator=is_narrator,
        language=_text(entry.get("language"), "zh"),
        category=_text(entry.get("category"))
        or ("narrator" if is_narrator else "character"),
        source=_text(entry.get("source"), "custom"),
        favorite=_coerce_bool(entry.get("favorite")),
        default_cfg=_legal_cfg(entry.get("default_cfg")),
        sample_text=_text(entry.get("sample_text")),
        has_sample=bool(voice_id) and voice_store.has_sample(voice_id),
        timbre_tags=_coerce_tags(
            entry.get("timbre_tags") or entry.get("timbreTags")
        ),
        persona_tags=_coerce_tags(
            entry.get("persona_tags") or entry.get("personaTags")
        ),
        genres=_coerce_tags(entry.get("genres")),
        base_cps=_legal_cps(entry.get("base_cps")),
        pack_name=_text(entry.get("pack_name") or entry.get("packName")),
    )


def _find_preset(voice_id: str) -> Any:
    for preset in DEFAULT_VOICES:
        if preset.voice_id == voice_id:
            return preset
    return None


def _voice_available_locally(voice_store: VoiceStore, voice_id: str) -> bool:
    """True when the voice is already installed (catalog, file or preset)."""
    target = _text(voice_id)
    if not target:
        return False
    try:
        if voice_store.get_voice(target) is not None:
            return True
    except Exception:  # noqa: BLE001 - catalog access is advisory
        pass
    try:
        if (voice_store.voices_dir / f"{target}.breeze").is_file():
            return True
    except Exception:  # noqa: BLE001 - storage access is advisory
        pass
    return _find_preset(target) is not None


async def _encode_opus(
    pcm: bytes,
    rate: int,
    config: StudioConfig,
    *,
    tempo: float | None = None,
) -> tuple[bytes, int, bytes]:
    """Encode PCM/WAV to Ogg/Opus, returning ``(pcm, rate, opus)``."""
    pcm, rate = strip_wav_header_if_needed(pcm, SAMPLE_RATE)
    resolved_tempo = (
        float(tempo)
        if tempo is not None
        else float(getattr(config, "output_tempo", 1.0) or 1.0)
    )
    opus = await asyncio.to_thread(
        postprocess_pcm_to_opus,
        pcm,
        rate,
        ffmpeg_bin=config.ffmpeg_bin,
        tempo=resolved_tempo,
    )
    return pcm, rate, opus


_DEFAULT_AUDITION_LINE = "此事绝无转圜余地，你还是自己掂量清楚吧。"


def _resolve_voice_name(
    voice_store: VoiceStore, voice_id: str, fallback: str = ""
) -> str:
    """Resolve a human-friendly voice name from catalog (incl. archived) or preset."""
    target = _text(voice_id)
    if not target:
        return ""
    try:
        catalog_entry = voice_store.get_voice(target)
    except Exception:  # noqa: BLE001 - catalog access is advisory
        catalog_entry = None
    if isinstance(catalog_entry, dict):
        name = _text(catalog_entry.get("name"))
        if name:
            return name
    preset = _find_preset(target)
    if preset is not None:
        preset_name = _text(getattr(preset, "name", ""))
        if preset_name:
            return preset_name
    return _text(fallback, target)


def _infer_character_voice_from_manifests(
    pack_store: PackStore,
    book_hash: str,
    match_names: set[str],
    preferred_digest: str = "",
    *,
    is_narrator: bool = False,
) -> tuple[str, str]:
    """Scan ready manifests to infer the most recent voice_id/voiceName for a role."""
    rows = [
        row
        for row in pack_store.get_book_chapters(book_hash)
        if str(row.get("status") or "") == "ready"
    ][:20]
    ordered: list[str] = []
    wanted = _text(preferred_digest).lower()
    if wanted:
        ordered.append(wanted)
    for row in rows:
        digest = _text(row.get("content_digest")).lower()
        if digest and digest not in ordered:
            ordered.append(digest)
    for digest in ordered:
        try:
            manifest = pack_store.load_manifest(book_hash, digest)
        except ValueError:
            continue
        if not isinstance(manifest, dict):
            continue
        for segment in manifest.get("segments") or []:
            if not isinstance(segment, dict):
                continue
            speaker = str(segment.get("speaker") or "").strip()
            if is_narrator:
                is_dialogue = segment.get("isDialogue")
                if is_dialogue and speaker not in {"", "旁白"}:
                    continue
                if speaker and speaker not in match_names and is_dialogue:
                    continue
            elif speaker not in match_names:
                continue
            voice_id = _text(
                segment.get("voiceId") or segment.get("voice_id")
            )
            if not voice_id:
                continue
            voice_name = _text(
                segment.get("voiceName") or segment.get("voice_name"),
                voice_id,
            )
            return voice_id, voice_name
    return "", ""


def _cast_match_names(
    cast_store: CastStore, book_hash: str, character_name: str
) -> tuple[set[str], list[Any]]:
    """Return the speaker names to match plus the loaded cast entries."""
    entries = cast_store.load_cast(book_hash)
    names: set[str] = {character_name}
    for entry in entries:
        if entry.name == character_name or character_name in (entry.aliases or []):
            names.add(entry.name)
            for alias in entry.aliases or []:
                clean = _text(alias)
                if clean:
                    names.add(clean)
    return names, entries


def _cast_line_candidates(
    pack_store: PackStore,
    book_hash: str,
    match_names: set[str],
    *,
    content_digest: str = "",
) -> list[tuple[str, dict[str, str]]]:
    """Collect dialogue lines for ``match_names`` from target and ready chapters."""
    rows = [
        row
        for row in pack_store.get_book_chapters(book_hash)
        if str(row.get("status") or "") == "ready"
    ][:20]
    ordered: list[str] = []
    wanted = _text(content_digest).lower()
    if wanted:
        ordered.append(wanted)
    for row in rows:
        digest = _text(row.get("content_digest")).lower()
        if digest and digest not in ordered:
            ordered.append(digest)

    found: list[tuple[str, dict[str, str]]] = []
    for digest in ordered:
        try:
            manifest = pack_store.load_manifest(book_hash, digest)
        except ValueError:
            continue
        if not isinstance(manifest, dict):
            continue
        for segment in manifest.get("segments") or []:
            if not isinstance(segment, dict):
                continue
            speaker = str(segment.get("speaker") or "").strip()
            if speaker not in match_names:
                continue
            text = str(
                segment.get("text") or segment.get("ttsText") or ""
            ).strip()
            if not text:
                continue
            found.append(
                (
                    digest,
                    {
                        "segmentId": _text(
                            segment.get("segmentId")
                            or segment.get("segment_id")
                        ),
                        "text": text,
                        "emotion": _text(segment.get("emotion")),
                    },
                )
            )
    return found


def _preferred_cast_lines(
    candidates: list[tuple[str, dict[str, str]]], limit: int = 3
) -> list[dict[str, str]]:
    """Pick 1-3 lines, preferring 12-45 character dialogue then any valid line."""
    selected: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(digest: str, line: dict[str, str]) -> None:
        key = (digest, line["segmentId"], line["text"])
        if key in seen:
            return
        seen.add(key)
        selected.append(line)

    for digest, line in candidates:
        if 12 <= len(line["text"]) <= 45:
            add(digest, line)
            if len(selected) >= limit:
                return selected
    for digest, line in candidates:
        add(digest, line)
        if len(selected) >= limit:
            break
    return selected


def _voice_attr(voice: Any, *names: str, default: Any = None) -> Any:
    """Read the first present attribute/key, tolerating dicts and profiles."""
    if isinstance(voice, dict):
        for name in names:
            if name in voice and voice[name] is not None:
                return voice[name]
        return default
    for name in names:
        value = getattr(voice, name, None)
        if value is not None:
            return value
    return default


def _recommendation_meta(voice: Any) -> dict[str, Any]:
    """Extra recommendation fields shared by cast and narrator candidates."""
    voice_id = _text(_voice_attr(voice, "voice_id", "voiceId", "id", default=""))
    installed = _coerce_bool(
        _voice_attr(voice, "installed", default=True), default=True
    )
    if installed:
        sample_url = f"/api/desktop/voices/{voice_id}/sample"
    else:
        sample_url = f"/api/desktop/registry/voices/{voice_id}/sample"
    return {
        "installed": installed,
        "sampleUrl": sample_url,
        "timbreTags": _coerce_tags(
            _voice_attr(voice, "timbre_tags", "timbreTags", default=[])
        ),
        "personaTags": _coerce_tags(
            _voice_attr(voice, "persona_tags", "personaTags", default=[])
        ),
        "genres": _coerce_tags(_voice_attr(voice, "genres", default=[])),
        "packName": _text(
            _voice_attr(voice, "pack_name", "packName", default="")
        ),
        "gender": _text(_voice_attr(voice, "gender", default=""), "U"),
        "age": _text(
            _voice_attr(voice, "age_group", "ageGroup", "age", default="")
        ),
    }


async def _registry_recommendation_voices(
    state: Any, local_ids: set[str]
) -> list[dict[str, Any]]:
    """Compatible, not-yet-installed online voices for manual casting.

    The registry index is read from the store's TTL cache/fetch; any network or
    cache failure simply means "no online candidates" so the drawer still works
    offline.
    """
    registry_store = getattr(state, "registry_store", None)
    config = getattr(state, "config", None)
    voice_store = getattr(state, "voice_store", None)
    urls = list(getattr(config, "voice_registry_urls", None) or [])
    if registry_store is None or not urls:
        return []

    entries: list[dict[str, Any]] = []
    fetch = getattr(registry_store, "fetch_registries", None)
    if callable(fetch):
        try:
            fetched = await fetch(urls)
        except Exception:  # noqa: BLE001 - recommendations never fail offline
            fetched = None
        if isinstance(fetched, dict):
            entries = [
                dict(entry)
                for entry in fetched.get("voices") or []
                if isinstance(entry, dict)
            ]
    if not entries:
        cached = getattr(registry_store, "voices", None)
        if isinstance(cached, dict):
            cached = list(cached.values())
        if isinstance(cached, (list, tuple)):
            entries = [
                dict(entry) for entry in cached if isinstance(entry, dict)
            ]
    if not entries:
        return []

    diff_fn = getattr(registry_store, "diff_with_local", None)
    if callable(diff_fn):
        try:
            diffed = diff_fn(entries)
        except Exception:  # noqa: BLE001 - raw entries still rank fine
            diffed = None
        if isinstance(diffed, list):
            entries = diffed

    pool: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        voice_id = _text(entry.get("voice_id") or entry.get("id"))
        if not voice_id or voice_id in local_ids:
            continue
        if entry.get("compatible") is False:
            continue
        status = _text(entry.get("status"))
        if status and status != "not_installed":
            continue
        if voice_store is not None:
            try:
                if voice_store.get_voice(voice_id) is not None:
                    continue
                if (
                    voice_store.voices_dir / f"{voice_id}.breeze"
                ).is_file():
                    continue
            except Exception:  # noqa: BLE001 - storage lookups are advisory
                pass
        pack_ids = _coerce_tags(entry.get("pack_ids"))
        pack_name = _text(entry.get("pack_name")) or (
            pack_ids[0] if pack_ids else ""
        )
        pool.append(
            {
                "voice_id": voice_id,
                "name": _text(entry.get("name"), voice_id),
                "description": _text(entry.get("description")),
                "voice_type": _text(entry.get("voice_type"), "personal"),
                "gender": _text(entry.get("gender"), "U"),
                "age": _text(
                    entry.get("age")
                    or entry.get("ageGroup")
                    or entry.get("age_group")
                ),
                "ageGroup": _text(
                    entry.get("age")
                    or entry.get("ageGroup")
                    or entry.get("age_group")
                ),
                "tags": _coerce_tags(entry.get("tags")),
                "is_narrator": _coerce_bool(entry.get("is_narrator")),
                "category": _text(entry.get("category")),
                "language": _text(entry.get("language"), "zh"),
                "timbre_tags": _coerce_tags(entry.get("timbre_tags")),
                "persona_tags": _coerce_tags(entry.get("persona_tags")),
                "genres": _coerce_tags(entry.get("genres")),
                "pack_name": pack_name,
                "registry_source": _text(
                    entry.get("registry_source") or entry.get("registry_id")
                ),
                "base_cps": entry.get("base_cps"),
                "installed": False,
                "sample_url": (
                    f"/api/desktop/registry/voices/{voice_id}/sample"
                ),
            }
        )
    return pool


def _narrator_recommendations(
    voices: list[Any],
    chapter_used_voices: dict[str, list[str]],
    limit: int,
    *,
    include_meta: bool = False,
) -> list[dict[str, Any]]:
    """Rank narrator-capable voices by favourite, match and chapter occupancy."""
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for order, voice in enumerate(voices):
        voice_id = _text(_voice_attr(voice, "voice_id", "voiceId", "id"))
        if not voice_id:
            continue
        is_narrator = _coerce_bool(
            _voice_attr(voice, "is_narrator", "isNarrator", default=False)
        )
        marker = " ".join(
            [
                str(_voice_attr(voice, "name", default="") or ""),
                str(_voice_attr(voice, "description", default="") or ""),
                str(_voice_attr(voice, "voice_type", "voiceType", default="") or ""),
                str(_voice_attr(voice, "category", default="") or ""),
                *[
                    str(tag)
                    for tag in _coerce_tags(
                        _voice_attr(voice, "tags", default=[])
                    )
                ],
                *[
                    str(tag)
                    for tag in _coerce_tags(
                        _voice_attr(
                            voice, "persona_tags", "personaTags", default=[]
                        )
                    )
                ],
                *[
                    str(tag)
                    for tag in _coerce_tags(
                        _voice_attr(
                            voice, "timbre_tags", "timbreTags", default=[]
                        )
                    )
                ],
            ]
        ).casefold()
        narrator_like = is_narrator or any(
            key in marker for key in ("旁白", "叙述", "讲述", "narrat")
        )
        if not narrator_like:
            continue
        score = 0
        reasons: list[str] = []
        if _coerce_bool(_voice_attr(voice, "favorite", default=False)):
            score += 1000
            reasons.append("已收藏")
        if is_narrator:
            score += 300
            reasons.append("旁白音色")
        else:
            score += 100
            reasons.append("具备旁白特征")
        occupied = chapter_used_voices.get(voice_id, [])
        if occupied:
            score -= 10000
            reasons.append("同章音色已被占用：" + "、".join(occupied))
        else:
            score += 50
            reasons.append("当前章节未占用")
        item = {
            "voice_id": voice_id,
            "name": _text(_voice_attr(voice, "name", default=""), voice_id),
            "score": score,
            "reasons": reasons,
            "occupiedBy": list(occupied),
        }
        if include_meta:
            item.update(_recommendation_meta(voice))
        scored.append((score, order, item))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:limit]]


def _validate_patch_updates(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalise a ``PATCH /voices/{id}`` payload."""
    string_fields = {
        "name": "name",
        "description": "description",
        "age": "age",
        "language": "language",
        "category": "category",
    }
    updates: dict[str, Any] = {}
    for key, field in string_fields.items():
        if key not in payload:
            continue
        value = payload[key]
        if not isinstance(value, str):
            raise HTTPException(status_code=400, detail=f"{key} must be a string")
        updates[field] = value

    sample_key = (
        "sample_text" if "sample_text" in payload else "sampleText"
        if "sampleText" in payload
        else ""
    )
    if sample_key:
        value = payload[sample_key]
        if not isinstance(value, str):
            raise HTTPException(status_code=400, detail="sample_text must be a string")
        updates["sample_text"] = value

    if "gender" in payload:
        value = payload["gender"]
        if not isinstance(value, str) or value.upper() not in _VALID_GENDERS:
            raise HTTPException(
                status_code=400, detail="gender must be one of M, F, U"
            )
        updates["gender"] = value.upper()

    if "tags" in payload:
        value = payload["tags"]
        if not isinstance(value, list) or any(
            not isinstance(item, str) for item in value
        ):
            raise HTTPException(
                status_code=400, detail="tags must be a list of strings"
            )
        updates["tags"] = list(value)

    for field, aliases in (
        ("timbre_tags", ("timbre_tags", "timbreTags")),
        ("persona_tags", ("persona_tags", "personaTags")),
        ("genres", ("genres",)),
    ):
        alias = next((key for key in aliases if key in payload), "")
        if not alias:
            continue
        value = payload[alias]
        if not isinstance(value, list) or any(
            not isinstance(item, str) for item in value
        ):
            raise HTTPException(
                status_code=400, detail=f"{field} must be a list of strings"
            )
        updates[field] = list(value)

    cps_alias = (
        "base_cps" if "base_cps" in payload else "baseCps"
        if "baseCps" in payload
        else ""
    )
    if cps_alias:
        try:
            updates["base_cps"] = _require_cps(payload[cps_alias])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    pack_alias = (
        "pack_name" if "pack_name" in payload else "packName"
        if "packName" in payload
        else ""
    )
    if pack_alias:
        value = payload[pack_alias]
        if not isinstance(value, str):
            raise HTTPException(
                status_code=400, detail="pack_name must be a string"
            )
        updates["pack_name"] = value

    for alias in ("is_narrator", "isNarrator"):
        if alias in payload:
            value = payload[alias]
            if not isinstance(value, bool):
                raise HTTPException(status_code=400, detail="is_narrator must be a boolean")
            updates["is_narrator"] = value
            break

    if "favorite" in payload:
        value = payload["favorite"]
        if not isinstance(value, bool):
            raise HTTPException(status_code=400, detail="favorite must be a boolean")
        updates["favorite"] = value

    cfg_alias = (
        "default_cfg" if "default_cfg" in payload else "defaultCfg"
        if "defaultCfg" in payload
        else ""
    )
    if cfg_alias:
        try:
            updates["default_cfg"] = _require_cfg(payload[cfg_alias])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return updates


def _validate_bake_overrides(raw: Any) -> dict[str, dict[str, Any]]:
    """Validate the optional per-preset overrides of the bake endpoint."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="overrides must be an object")
    validated: dict[str, dict[str, Any]] = {}
    for voice_id, item in raw.items():
        if not isinstance(item, dict):
            raise HTTPException(
                status_code=400, detail="Each override must be an object"
            )
        entry: dict[str, Any] = {}
        if "seed" in item:
            seed = item["seed"]
            if isinstance(seed, bool) or not isinstance(seed, int):
                raise HTTPException(
                    status_code=400, detail="override seed must be an integer"
                )
            entry["seed"] = seed
        if "description" in item:
            if not isinstance(item["description"], str):
                raise HTTPException(
                    status_code=400, detail="override description must be a string"
                )
            entry["description"] = item["description"]
        if "sampleText" in item:
            if not isinstance(item["sampleText"], str):
                raise HTTPException(
                    status_code=400, detail="override sampleText must be a string"
                )
            entry["sampleText"] = item["sampleText"]
        if "cfgScale" in item:
            try:
                entry["cfgScale"] = _require_cfg(
                    item["cfgScale"], field="override cfgScale"
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        validated[str(voice_id)] = entry
    return validated


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------
def create_desktop_router() -> APIRouter:
    """Build the router with all desktop management routes."""
    router = APIRouter(prefix="/api/desktop", tags=["desktop"])

    # ------------------------------------------------------------------
    # 1. Async tasks
    # ------------------------------------------------------------------
    @router.get("/tasks")
    async def list_tasks(request: Request, limit: int = 50) -> dict[str, Any]:
        manager: DesktopTaskManager = request.app.state.task_manager
        return {"tasks": manager.list_tasks(limit=limit)}

    @router.get("/tasks/{task_id}")
    async def get_task(request: Request, task_id: str) -> dict[str, Any]:
        manager: DesktopTaskManager = request.app.state.task_manager
        task = manager.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return task

    @router.post("/tasks/{task_id}/cancel")
    async def cancel_task(request: Request, task_id: str) -> dict[str, Any]:
        manager: DesktopTaskManager = request.app.state.task_manager
        task = manager.cancel_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return task

    # ------------------------------------------------------------------
    # 2. Engine control
    # ------------------------------------------------------------------
    @router.get("/engine/status")
    async def engine_status(request: Request) -> dict[str, Any]:
        supervisor = _supervisor(request)
        if supervisor is not None:
            return supervisor.status()
        config = _config(request.app.state)
        try:
            parallel_slots = max(1, int(config.tts_parallel_slots or 1))
        except (TypeError, ValueError):
            parallel_slots = 1
        return {
            "state": "remote" if _is_remote_mode(config) else "stopped",
            "managed": False,
            "parallel_slots": parallel_slots,
            "needs_restart_for_voices": False,
            "pid": None,
            "uptime_sec": 0.0,
            "last_error": "",
        }

    @router.post("/engine/graceful-restart")
    async def engine_graceful_restart(request: Request) -> dict[str, Any]:
        supervisor = _supervisor(request)
        if supervisor is None:
            raise HTTPException(
                status_code=400, detail="Engine supervisor is unavailable"
            )
        state = request.app.state
        reloader = getattr(state, "engine_reloader", None)
        worker = getattr(state, "worker", None)
        gate = getattr(state, "gate", None)
        pending = getattr(state, "graceful_restart_task", None)
        if pending is not None and not pending.done():
            return {
                "scheduled": True,
                "restarted": False,
                "status": supervisor.status(),
            }

        gate_active = bool(
            getattr(gate, "is_realtime_active", False) if gate is not None else False
        )
        has_active_slots = bool(worker is not None and int(worker.active_slots or 0) > 0)
        if reloader is None:
            raise HTTPException(
                status_code=400, detail="Engine reload coordinator is unavailable"
            )

        if has_active_slots or gate_active:
            # Keep the worker paused immediately; the coordinator takes its own
            # hold while it drains slots and the realtime gate before restart.
            if worker is not None:
                worker.acquire_system_hold()

            async def _restart_when_idle() -> None:
                try:
                    await reloader.graceful_restart(wait_ready=False)
                finally:
                    if worker is not None:
                        worker.release_system_hold()
                    state.graceful_restart_task = None

            state.graceful_restart_task = asyncio.create_task(
                _restart_when_idle()
            )
            return {
                "scheduled": True,
                "restarted": False,
                "status": supervisor.status(),
            }

        result = await reloader.graceful_restart(wait_ready=False)
        return {
            "scheduled": False,
            "restarted": bool(result.get("restarted")),
            "status": supervisor.status(),
        }

    @router.post("/engine/{action}")
    async def engine_action(request: Request, action: str) -> dict[str, Any]:
        if action not in _ENGINE_ACTIONS:
            raise HTTPException(status_code=400, detail=f"Unknown engine action: {action}")
        supervisor = _supervisor(request)
        if supervisor is None:
            raise HTTPException(status_code=400, detail="Engine supervisor is unavailable")
        method = getattr(supervisor, action)
        if action in {"start", "restart"}:
            await asyncio.to_thread(method, wait=False)
        else:
            await asyncio.to_thread(method)
        return supervisor.status()

    # ------------------------------------------------------------------
    # 3. Logs
    # ------------------------------------------------------------------
    @router.get("/logs")
    async def get_logs(
        request: Request,
        channel: str = "studio",
        since: int = 0,
        limit: int = 500,
    ) -> dict[str, Any]:
        supervisor = _supervisor(request)
        if supervisor is None:
            return {"entries": [], "next_seq": since}
        return supervisor.get_logs(channel, since=since, limit=limit)

    @router.post("/logs/clear")
    async def clear_logs(request: Request, channel: str = "studio") -> dict[str, Any]:
        supervisor = _supervisor(request)
        if supervisor is not None:
            supervisor.clear_logs(channel)
        return {"cleared": True, "channel": channel}

    # ------------------------------------------------------------------
    # 4. Metrics
    # ------------------------------------------------------------------
    @router.get("/metrics")
    async def metrics(request: Request) -> dict[str, Any]:
        worker: StudioWorker = request.app.state.worker
        manager: DesktopTaskManager = request.app.state.task_manager
        data = dict(worker.get_metrics())
        data["active_tasks"] = sum(
            1
            for task in manager.list_tasks(50)
            if task.get("status") in {"queued", "running"}
        )
        return data

    # ------------------------------------------------------------------
    # 5. Config center
    # ------------------------------------------------------------------
    @router.get("/config")
    async def get_config(request: Request) -> dict[str, Any]:
        state = request.app.state
        config = _config(state)
        path = _config_path(state)
        pack_store = getattr(state, "pack_store", None)
        active_data_dir = (
            Path(pack_store.data_dir)
            if pack_store is not None
            else config.resolved_data_dir()
        )
        return {
            "config": masked_config_dict(config),
            "configPath": str(path),
            "workspaceDir": str(resolve_workspace_dir(path)),
            "resolvedDataDir": str(active_data_dir),
            "resolvedExportDir": str(
                config.resolved_export_dir(active_data_dir)
            ),
        }

    @router.put("/config")
    async def put_config(
        request: Request, payload: dict[str, Any] = Body(...)
    ) -> dict[str, Any]:
        state = request.app.state
        config = _config(state)
        path = _config_path(state)
        new_config, flags = apply_config_update(config, payload)
        save_config(new_config, path)
        for field in dataclasses.fields(StudioConfig):
            setattr(config, field.name, getattr(new_config, field.name))
        voice_store = getattr(state, "voice_store", None)
        update_dirs = getattr(voice_store, "update_dirs", None)
        if callable(update_dirs):
            update_dirs(
                config.resolved_voices_dir(),
                config.resolved_seed_wavs_dir(),
            )
        supervisor = _supervisor(request)
        if supervisor is not None:
            supervisor.update_config(config)
        return {
            "saved": True,
            "needs_engine_restart": bool(flags["needs_engine_restart"]),
            "needs_app_restart": bool(flags["needs_app_restart"]),
            "config": masked_config_dict(config),
        }

    # ------------------------------------------------------------------
    # 6. LLM connectivity test
    # ------------------------------------------------------------------
    @router.post("/llm/test")
    async def test_llm(
        request: Request, payload: dict[str, Any] | None = Body(default=None)
    ) -> dict[str, Any]:
        body = payload or {}
        config = _config(request.app.state)
        base_url = _text(body.get("llm_base_url"), config.llm_base_url)
        model = _text(body.get("llm_model"), config.llm_model)

        incoming_key = body.get("llm_api_key")
        if (
            not isinstance(incoming_key, str)
            or not incoming_key.strip()
            or incoming_key.strip() == mask_secret(config.llm_api_key)
            or "****" in incoming_key
        ):
            api_key = config.llm_api_key
        else:
            api_key = incoming_key.strip()

        if not base_url or not model:
            return {
                "ok": False,
                "latencyMs": 0,
                "model": model,
                "error": "llm_base_url and llm_model are required",
            }

        raw_timeout = body.get("llm_timeout_sec")
        try:
            timeout = float(raw_timeout if raw_timeout is not None else config.llm_timeout_sec)
        except (TypeError, ValueError):
            timeout = float(config.llm_timeout_sec or 15.0)
        timeout = min(timeout, 15.0)
        if timeout <= 0:
            timeout = min(float(config.llm_timeout_sec or 15.0), 15.0) or 15.0

        request_body = {
            "model": model,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 4,
        }
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                kwargs: dict[str, Any] = {"json": request_body}
                if headers:
                    kwargs["headers"] = headers
                response = await client.post(
                    f"{base_url.rstrip('/')}/chat/completions", **kwargs
                )
            latency_ms = int((time.perf_counter() - started) * 1000)
            if 200 <= int(response.status_code) < 300:
                return {"ok": True, "latencyMs": latency_ms, "model": model}
            detail = getattr(response, "text", "") or ""
            error = f"HTTP {response.status_code}: {detail}".strip()
            return {
                "ok": False,
                "latencyMs": latency_ms,
                "model": model,
                "error": _redact(error, api_key, config.llm_api_key)[:500],
            }
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI as a result
            latency_ms = int((time.perf_counter() - started) * 1000)
            return {
                "ok": False,
                "latencyMs": latency_ms,
                "model": model,
                "error": _redact(str(exc) or exc.__class__.__name__, api_key, config.llm_api_key),
            }

    # ------------------------------------------------------------------
    # 7. Pair info and SVG QR code
    # ------------------------------------------------------------------
    @router.get("/pair-info")
    async def pair_info(request: Request, ip: str | None = None) -> dict[str, Any]:
        config = _config(request.app.state)
        lan_ips = detect_lan_ips()
        selected_ip = ip or (lan_ips[0] if lan_ips else "127.0.0.1")
        studio_url = f"http://{selected_ip}:{config.port}"
        payload = json.dumps(
            {"url": studio_url, "token": config.studio_token},
            ensure_ascii=False,
        )
        qr = segno.make(payload)
        buffer = io.BytesIO()
        svg_options = {
            "xmldecl": False,
            "scale": 5,
            "border": 2,
            "dark": _QR_DARK,
            "light": _QR_LIGHT,
        }
        # ``segno`` exposes ``save(kind="svg")``; some versions also ship the
        # historical ``svg()`` helper, so prefer it when available.
        svg_writer = getattr(qr, "svg", None)
        if callable(svg_writer):
            svg_writer(buffer, **svg_options)
        else:
            qr.save(buffer, kind="svg", **svg_options)
        raw_svg = buffer.getvalue()
        svg_str = (
            raw_svg.decode("utf-8")
            if isinstance(raw_svg, (bytes, bytearray))
            else str(raw_svg)
        )
        return {
            "lanIps": lan_ips,
            "selectedIp": selected_ip,
            "port": config.port,
            "studioUrl": studio_url,
            "hasToken": bool((config.studio_token or "").strip()),
            "token": config.studio_token,
            "qrSvg": svg_str,
        }

    # ------------------------------------------------------------------
    # 8. Local book import
    # ------------------------------------------------------------------
    @router.post("/books/parse-local")
    async def parse_local(request: Request) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        try:
            if _content_type(request) == "multipart/form-data":
                form = await request.form()
                upload = form.get("file")
                if upload is None or not hasattr(upload, "read"):
                    raise HTTPException(status_code=400, detail="file upload is required")
                raw = await upload.read()
                filename = _text(getattr(upload, "filename", ""), "book.txt")
                chapter_regex = _text(form.get("chapterRegex"), "") or None
                parsed = parse_local_book(
                    file_bytes=raw,
                    filename=filename,
                    chapter_regex=chapter_regex,
                )
            else:
                body = await _request_payload(request)
                file_path = _text(body.get("filePath"))
                if not file_path:
                    raise HTTPException(status_code=400, detail="filePath is required")
                chapter_regex = _text(body.get("chapterRegex"), "") or None
                parsed = parse_local_book(file_path, chapter_regex=chapter_regex)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc) or "File not found") from exc

        existing = {
            str(row.get("content_digest") or ""): row.get("status")
            for row in pack_store.get_book_chapters(parsed["bookHash"])
        }
        for chapter in parsed.get("chapters") or []:
            chapter["existingStatus"] = existing.get(chapter.get("contentDigest"))
        return parsed

    @router.post("/books/import-enqueue")
    async def import_enqueue(
        request: Request, payload: dict[str, Any] = Body(...)
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        worker: StudioWorker = state.worker

        book_url = _text(payload.get("bookUrl"))
        if not book_url:
            raise HTTPException(status_code=400, detail="bookUrl is required")
        chapters = payload.get("chapters")
        if not isinstance(chapters, list) or not chapters:
            raise HTTPException(status_code=400, detail="chapters must not be empty")
        book_title = _text(payload.get("bookTitle"))

        try:
            provided_hash = _text(payload.get("bookHash"))
            book_hash = (
                pack_store.validate_book_hash(provided_hash)
                if provided_hash
                else hashlib.md5(book_url.encode("utf-8")).hexdigest()
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        skip_ready = _coerce_bool(payload.get("skipReady"), default=True)
        existing = {
            str(row.get("content_digest") or ""): row.get("status")
            for row in pack_store.get_book_chapters(book_hash)
        }

        entries: list[dict[str, Any]] = []
        skipped_ready = 0
        try:
            for index, chapter in enumerate(chapters):
                if not isinstance(chapter, dict):
                    raise HTTPException(
                        status_code=400, detail="Each chapter must be an object"
                    )
                chapter_title = _text(chapter.get("chapterTitle"))
                paragraphs = chapter.get("paragraphs") or []
                if not isinstance(paragraphs, list):
                    raise HTTPException(
                        status_code=400, detail="chapter.paragraphs must be a list"
                    )
                chapter_index = (
                    int(chapter["chapterIndex"])
                    if chapter.get("chapterIndex") is not None
                    else index
                )
                chapter_url = _text(chapter.get("chapterUrl"))
                digest = _text(chapter.get("contentDigest")).lower()
                includes_title = chapter.get("includesTitle")
                if digest:
                    digest = pack_store.validate_content_digest(digest)
                    if includes_title is None:
                        _, includes_title = compute_content_digest(
                            paragraphs, chapter_title
                        )
                else:
                    digest, computed_includes_title = compute_content_digest(
                        paragraphs, chapter_title
                    )
                    if includes_title is None:
                        includes_title = computed_includes_title
                if skip_ready and existing.get(digest) == "ready":
                    skipped_ready += 1
                    continue
                pack_store.save_source(
                    book_hash,
                    digest,
                    {
                        "schemaVersion": 2,
                        "bookUrl": book_url,
                        "bookTitle": book_title,
                        "bookHash": book_hash,
                        "chapterUrl": chapter_url,
                        "chapterIndex": chapter_index,
                        "chapterTitle": chapter_title,
                        "paragraphs": paragraphs,
                        "contentDigest": digest,
                        "includesTitle": bool(includes_title),
                        "stylePreset": "default",
                        "dramaMode": "ai_director",
                        "narratorVoiceId": "",
                        "narratorVoiceName": "",
                        "pronunciationMap": {},
                        "defaultVoices": {},
                        "cast": [],
                    },
                )
                entries.append(
                    {
                        "contentDigest": digest,
                        "chapterIndex": chapter_index,
                        "chapterUrl": chapter_url,
                        "chapterTitle": chapter_title,
                    }
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = f"job_{int(time.time())}_{secrets.token_hex(3)}"
        pack_store.upsert_job_and_chapters(
            job_id, book_hash, book_url, entries, book_title
        )
        worker.notify()
        return {
            "jobId": job_id,
            "bookHash": book_hash,
            "bookUrl": book_url,
            "enqueued": len(entries),
            "skippedReady": skipped_ready,
            "total": len(chapters),
        }

    # ------------------------------------------------------------------
    # 9. Disk / space management
    # ------------------------------------------------------------------
    @router.delete("/books/{book_hash}")
    async def delete_book(
        request: Request, book_hash: str, deleteCast: bool = False
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        cast_store: CastStore = state.cast_store
        try:
            freed = pack_store.delete_book(book_hash)
        except ActiveChapterError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        book_hash = book_hash.strip().lower()
        if deleteCast:
            cast_path = cast_store.cast_path(book_hash)
            if cast_path.is_file():
                cast_path.unlink()
        return {"deleted": True, "bookHash": book_hash, "freedBytes": freed}

    @router.delete("/packs/{book_hash}/{content_digest}")
    async def delete_pack(
        request: Request, book_hash: str, content_digest: str
    ) -> dict[str, Any]:
        pack_store: PackStore = request.app.state.pack_store
        try:
            freed = pack_store.delete_pack(book_hash, content_digest)
        except ActiveChapterError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "deleted": True,
            "bookHash": book_hash.strip().lower(),
            "contentDigest": content_digest.strip().lower(),
            "freedBytes": freed,
        }

    # ------------------------------------------------------------------
    # 10. Export MP3 / M4B
    # ------------------------------------------------------------------
    @router.post("/books/{book_hash}/export")
    async def export_book(
        request: Request,
        book_hash: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        config: StudioConfig = state.config
        manager: DesktopTaskManager = state.task_manager
        body = payload or {}
        try:
            book_hash = pack_store.validate_book_hash(book_hash)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        fmt = _text(body.get("format"), "mp3").lower()
        if fmt not in _EXPORT_FORMATS:
            raise HTTPException(
                status_code=400, detail=f"Unsupported export format: {fmt!r}"
            )
        content_digests = body.get("contentDigests")
        if content_digests is not None and not isinstance(content_digests, list):
            raise HTTPException(
                status_code=400, detail="contentDigests must be a list"
            )
        output_dir = (
            _text(body.get("outputDir"), "")
            or str(config.resolved_export_dir(pack_store.data_dir))
        )
        bitrate = _text(body.get("bitrate"), config.mp3_bitrate)

        title = _text(body.get("title"), "")
        author = _text(body.get("author"), "")
        cover_path = _text(body.get("coverPath"), "")
        if cover_path and not Path(cover_path).expanduser().is_file():
            raise HTTPException(
                status_code=400,
                detail=f"Cover image not found: {cover_path}",
            )
        raw_gap = body.get("chapterGapMs", 0)
        if raw_gap is None:
            raw_gap = 0
        if isinstance(raw_gap, bool) or not isinstance(raw_gap, int):
            raise HTTPException(
                status_code=400,
                detail="chapterGapMs must be an integer between 0 and 5000",
            )
        chapter_gap_ms = int(raw_gap)
        if not 0 <= chapter_gap_ms <= 5000:
            raise HTTPException(
                status_code=400,
                detail="chapterGapMs must be between 0 and 5000",
            )

        async def runner(ctx: TaskContext) -> dict[str, Any]:
            try:
                return await asyncio.to_thread(
                    export_book_audio,
                    pack_store,
                    book_hash,
                    fmt=fmt,
                    content_digests=content_digests,
                    output_dir=output_dir,
                    ffmpeg_bin=config.ffmpeg_bin,
                    bitrate=bitrate,
                    title=title,
                    author=author,
                    cover_path=cover_path,
                    chapter_gap_ms=chapter_gap_ms,
                    on_progress=lambda current, total, message: ctx.update(
                        current=current, total=total, message=message
                    ),
                    is_cancelled=ctx.is_cancelled,
                )
            except ExportCancelledError as exc:
                raise TaskCancelledError(str(exc)) from exc

        return manager.submit(
            "export_audio",
            runner,
            exclusive_inference=False,
            message=f"Exporting {fmt.upper()}",
            dedupe_key=f"export:{book_hash}:{fmt}",
        )

    # ------------------------------------------------------------------
    # 11. Batch segment regeneration
    # ------------------------------------------------------------------
    @router.post("/packs/{book_hash}/{content_digest}/batch-regen")
    async def batch_regen(
        request: Request,
        book_hash: str,
        content_digest: str,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        worker: StudioWorker = state.worker
        manager: DesktopTaskManager = state.task_manager
        try:
            book_hash = pack_store.validate_book_hash(book_hash)
            content_digest = pack_store.validate_content_digest(content_digest)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        raw_segment_ids = payload.get("segmentIds")
        if not isinstance(raw_segment_ids, list) or not raw_segment_ids:
            raise HTTPException(
                status_code=400, detail="segmentIds must not be empty"
            )
        segment_ids = [_text(segment_id) for segment_id in raw_segment_ids]
        segment_ids = [segment_id for segment_id in segment_ids if segment_id]
        if not segment_ids:
            raise HTTPException(
                status_code=400, detail="segmentIds must not be empty"
            )
        if pack_store.load_manifest(book_hash, content_digest) is None:
            raise HTTPException(status_code=404, detail="Manifest not found")

        speaker = payload.get("speaker")
        voice_id = payload.get("voiceId")
        emotion = payload.get("emotion")
        try:
            cfg_scale = _optional_segment_cfg(
                payload.get("cfgScale", payload.get("cfg_scale"))
            )
            raw_pause = payload.get(
                "pauseAfterMs", payload.get("pause_after_ms")
            )
            pause_after_ms = (
                None if raw_pause is None else _optional_pause_ms(raw_pause)
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        async def runner(ctx: TaskContext) -> dict[str, Any]:
            total = len(segment_ids)
            if _can_use_batch_regen(worker):
                completed = 0

                def on_segment_done(seg_id: str, _result: dict[str, Any]) -> None:
                    nonlocal completed
                    completed += 1
                    ctx.update(
                        current=completed,
                        total=total,
                        message=f"Regenerated segment {seg_id}",
                    )

                batch_result = await worker.regenerate_segments_batch(
                    book_hash=book_hash,
                    content_digest=content_digest,
                    segment_ids=segment_ids,
                    speaker=speaker,
                    voice_id=voice_id,
                    emotion=emotion,
                    cfg_scale=cfg_scale,
                    pause_after_ms=pause_after_ms,
                    check_cancelled=ctx.check_cancelled,
                    on_segment_done=on_segment_done,
                )
                return {
                    "bookHash": book_hash,
                    "contentDigest": content_digest,
                    "regenerated": int(
                        (batch_result or {}).get("regenerated") or 0
                    ),
                    "packVersion": int(
                        (batch_result or {}).get("packVersion") or 0
                    ),
                }

            latest_pack_version = 0
            regenerated = 0
            for index, segment_id in enumerate(segment_ids):
                ctx.check_cancelled()
                result = await worker.regenerate_segment(
                    book_hash=book_hash,
                    content_digest=content_digest,
                    segment_id=segment_id,
                    speaker=speaker,
                    voice_id=voice_id,
                    emotion=emotion,
                    cfg_scale=cfg_scale,
                    pause_after_ms=pause_after_ms,
                )
                latest_pack_version = int(
                    (result or {}).get("packVersion") or latest_pack_version
                )
                regenerated += 1
                ctx.update(
                    current=index + 1,
                    total=total,
                    message=f"Regenerated segment {segment_id}",
                )
            return {
                "bookHash": book_hash,
                "contentDigest": content_digest,
                "regenerated": regenerated,
                "packVersion": latest_pack_version,
            }

        return manager.submit(
            "batch_regen",
            runner,
            exclusive_inference=True,
            total=len(segment_ids),
            message="Batch regenerating segments",
            dedupe_key=f"batch_regen:{book_hash}:{content_digest}",
        )

    # ------------------------------------------------------------------
    # 11b. Single-segment timing and take history
    # ------------------------------------------------------------------
    @router.patch(
        "/packs/{book_hash}/{content_digest}/segments/{segment_id}/timing"
    )
    async def update_segment_timing(
        request: Request,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        payload: dict[str, Any] = Body(...),
    ) -> SegmentRegenResponse:
        worker: StudioWorker = request.app.state.worker
        raw_pause = payload.get("pauseAfterMs")
        if raw_pause is None:
            raise HTTPException(
                status_code=400, detail="pauseAfterMs is required"
            )
        try:
            pause_after_ms = _optional_pause_ms(raw_pause)
            result = await worker.update_segment_timing(
                book_hash, content_digest, segment_id, pause_after_ms
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail=str(exc) or "Pack not found"
            ) from exc
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"Segment not found: {exc}"
            ) from exc
        return SegmentRegenResponse.model_validate(result)

    @router.get(
        "/packs/{book_hash}/{content_digest}/segments/{segment_id}/takes",
        response_model=SegmentTakesResponse,
    )
    async def list_segment_takes(
        request: Request,
        book_hash: str,
        content_digest: str,
        segment_id: str,
    ) -> SegmentTakesResponse:
        pack_store: PackStore = request.app.state.pack_store
        try:
            payload = pack_store.load_takes(
                book_hash, content_digest, segment_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return SegmentTakesResponse.model_validate(payload)

    @router.get(
        "/packs/{book_hash}/{content_digest}/segments/{segment_id}"
        "/takes/{take_id}.opus"
    )
    async def get_segment_take_audio(
        request: Request,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        take_id: str,
    ) -> Response:
        pack_store: PackStore = request.app.state.pack_store
        try:
            data = pack_store.read_take_bytes(
                book_hash, content_digest, segment_id, take_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail=str(exc) or "Take not found"
            ) from exc
        return Response(content=data, media_type="audio/ogg")

    @router.post(
        "/packs/{book_hash}/{content_digest}/segments/{segment_id}"
        "/takes/{take_id}/activate",
        response_model=SegmentRegenResponse,
    )
    async def activate_segment_take(
        request: Request,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        take_id: str,
    ) -> SegmentRegenResponse:
        worker: StudioWorker = request.app.state.worker
        try:
            result = await worker.activate_segment_take(
                book_hash, content_digest, segment_id, take_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail=str(exc) or "Take not found"
            ) from exc
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"Take not found: {exc}"
            ) from exc
        return SegmentRegenResponse.model_validate(result)

    # ------------------------------------------------------------------
    # 12. Cast-wide regeneration
    # ------------------------------------------------------------------
    @router.post("/books/{book_hash}/cast/{character_name}/regen-all")
    async def cast_regen_all(
        request: Request,
        book_hash: str,
        character_name: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        cast_store: CastStore = state.cast_store
        voice_store: VoiceStore = state.voice_store
        worker: StudioWorker = state.worker
        manager: DesktopTaskManager = state.task_manager
        config: StudioConfig = state.config
        registry_store = getattr(state, "registry_store", None)
        engine_reloader = getattr(state, "engine_reloader", None)
        body = payload or {}
        try:
            book_hash = pack_store.validate_book_hash(book_hash)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        character_name = _text(character_name)
        if not character_name:
            raise HTTPException(status_code=400, detail="character_name is required")

        if "scope" in body:
            scope = body.get("scope")
        else:
            scope = "book"
        if not isinstance(scope, str) or scope not in {"chapter", "book"}:
            raise HTTPException(
                status_code=400, detail="scope must be 'chapter' or 'book'"
            )
        content_digest = _text(body.get("contentDigest")).lower()
        if scope == "chapter":
            if not content_digest:
                raise HTTPException(
                    status_code=400,
                    detail="contentDigest is required when scope is 'chapter'",
                )
            try:
                content_digest = pack_store.validate_content_digest(content_digest)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if "lockCast" in body:
            lock_cast = body.get("lockCast")
            if not isinstance(lock_cast, bool):
                raise HTTPException(
                    status_code=400, detail="lockCast must be a boolean"
                )
        else:
            lock_cast = True
        if "skipMatchingVoice" in body:
            skip_matching_voice = body.get("skipMatchingVoice")
            if not isinstance(skip_matching_voice, bool):
                raise HTTPException(
                    status_code=400,
                    detail="skipMatchingVoice must be a boolean",
                )
        else:
            skip_matching_voice = None

        match_names, cast_entries = _cast_match_names(
            cast_store, book_hash, character_name
        )
        cast_entry = next(
            (
                entry
                for entry in cast_entries
                if entry.name == character_name
                or character_name in (entry.aliases or [])
            ),
            None,
        )

        voice_id = _text(body.get("voiceId"))
        if not voice_id and cast_entry is not None:
            voice_id = _text(cast_entry.voice_id)
        elif not voice_id and character_name == "旁白":
            saved_narrator = cast_store.load_narrator(book_hash)
            if saved_narrator is not None:
                voice_id = _text(saved_narrator.voice_id)
        if not voice_id:
            raise HTTPException(
                status_code=400,
                detail=f"No voice bound to character: {character_name}",
            )

        voice_is_local = _voice_available_locally(voice_store, voice_id)
        registry_urls = list(getattr(config, "voice_registry_urls", None) or [])
        # An unresolved voice is downloaded inside the async runner; locking it
        # into the cast up-front would create a ghost binding on failure.
        needs_registry_install = bool(
            not voice_is_local and registry_store is not None and registry_urls
        )

        def lock_cast_binding(*, fallback_name: str = "") -> bool:
            """Persist the requested voice on the cast/narrator binding and invalidate plans."""
            if not lock_cast:
                return False
            existing_name = (
                _text(cast_entry.voiceName) if cast_entry is not None else ""
            )
            voice_name = _resolve_voice_name(
                voice_store,
                voice_id,
                fallback=existing_name or fallback_name,
            )
            if character_name == "旁白":
                cast_store.save_narrator(
                    book_hash,
                    NarratorBinding(
                        voice_id=voice_id,
                        voiceName=voice_name,
                        lockedByUser=True,
                    ),
                )
                pack_store.invalidate_pending_plans(book_hash)
                return True
            if cast_entry is not None:
                cast_entry.voice_id = voice_id
                cast_entry.voiceName = voice_name
                cast_entry.lockedByUser = True
                cast_store.save_cast(book_hash, cast_entries)
            else:
                cast_entries.append(
                    CastEntry(
                        name=character_name,
                        voice_id=voice_id,
                        voiceName=voice_name,
                        lockedByUser=True,
                    )
                )
                cast_store.save_cast(book_hash, cast_entries)
            pack_store.invalidate_pending_plans(book_hash)
            return True

        if not needs_registry_install:
            # Local voices keep the existing synchronous lock + background regen.
            lock_cast_binding()

        raw_digests = body.get("contentDigests")
        wanted = (
            {_text(digest).lower() for digest in raw_digests if _text(digest)}
            if isinstance(raw_digests, list) and raw_digests
            else None
        )
        targets: list[tuple[str, str, str]] = []
        if scope == "chapter":
            manifests = [
                (content_digest, pack_store.load_manifest(book_hash, content_digest))
            ]
        else:
            manifests = []
            for row in pack_store.get_book_chapters(book_hash):
                if str(row.get("status") or "") != "ready":
                    continue
                digest = _text(row.get("content_digest")).lower()
                if wanted is not None and digest not in wanted:
                    continue
                manifests.append(
                    (digest, pack_store.load_manifest(book_hash, digest))
                )
        for digest, manifest in manifests:
            if not isinstance(manifest, dict):
                continue
            for segment in manifest.get("segments") or []:
                if not isinstance(segment, dict):
                    continue
                if str(segment.get("speaker") or "").strip() not in match_names:
                    continue
                segment_id = _text(
                    segment.get("segmentId") or segment.get("segment_id")
                )
                if segment_id:
                    targets.append(
                        (
                            digest,
                            segment_id,
                            _text(segment.get("voiceId")),
                        )
                    )

        matching_voice = [
            target for target in targets if target[2] == voice_id
        ]
        other_voice = [
            target for target in targets if target[2] != voice_id
        ]
        matched_total = len(targets)
        if skip_matching_voice is True:
            targets = other_voice
        elif skip_matching_voice is False:
            targets = list(targets)
        elif matching_voice and other_voice:
            # Auto-resume: a half-finished swap shows both old and new voices.
            targets = other_voice
        else:
            targets = list(targets)
        skipped = matched_total - len(targets)

        affected_segments: list[str] = []
        affected_digests: list[str] = []
        for digest, segment_id, _current_voice_id in targets:
            if segment_id not in affected_segments:
                affected_segments.append(segment_id)
            if digest not in affected_digests:
                affected_digests.append(digest)

        async def runner(ctx: TaskContext) -> dict[str, Any]:
            if needs_registry_install:
                ctx.update(message=f"正在下载在线音色 {voice_id}...")
                install_res = (
                    await registry_store.install_voices(
                        [voice_id], urls=registry_urls
                    )
                    or {}
                )
                installed_ids = set(install_res.get("installed") or [])
                installed_ids.update(install_res.get("updated") or [])
                failed_ids = {
                    _text(item.get("voice_id"))
                    for item in install_res.get("failed") or []
                    if isinstance(item, dict)
                }
                if voice_id in failed_ids or voice_id not in installed_ids:
                    detail = next(
                        (
                            _text(item.get("error"))
                            for item in install_res.get("failed") or []
                            if isinstance(item, dict)
                            and _text(item.get("voice_id")) == voice_id
                        ),
                        "",
                    )
                    raise RuntimeError(
                        f"在线音色 {voice_id} 下载安装失败"
                        + (f": {detail}" if detail else "")
                    )
                ctx.update(message="正在重启引擎加载新声纹...")
                if engine_reloader is None:
                    raise RuntimeError(
                        "引擎处于非托管模式，请先手动重启引擎加载新音色"
                    )
                reload_res = await engine_reloader.graceful_restart(
                    wait_ready=True, expected_voice_ids=[voice_id]
                )
                if not (reload_res or {}).get("restarted"):
                    raise RuntimeError(
                        "引擎处于非托管模式，请先手动重启引擎加载新音色"
                    )
                # Only now is the downloaded voice guaranteed usable; write the
                # correct binding and drop plans that still reference the old one.
                lock_cast_binding(fallback_name=voice_id)
                pack_store.invalidate_pending_plans(book_hash)

            latest_pack_version = 0
            regenerated = 0
            total = len(targets)
            if total:
                ctx.update(message=f"正在重算 {character_name} ...")
            grouped_targets: dict[str, list[str]] = {}
            for digest, segment_id, _current_voice_id in targets:
                grouped_targets.setdefault(digest, []).append(segment_id)
            if _can_use_batch_regen(worker):
                completed = 0

                for digest, seg_ids in grouped_targets.items():
                    def make_on_done() -> Any:
                        def on_segment_done(
                            seg_id: str, _result: dict[str, Any]
                        ) -> None:
                            nonlocal completed
                            completed += 1
                            ctx.update(
                                current=completed,
                                total=total,
                                message=(
                                    f"Regenerated {character_name} "
                                    f"segment {seg_id}"
                                ),
                            )

                        return on_segment_done

                    batch_result = await worker.regenerate_segments_batch(
                        book_hash=book_hash,
                        content_digest=digest,
                        segment_ids=seg_ids,
                        speaker=character_name,
                        voice_id=voice_id,
                        emotion=None,
                        check_cancelled=ctx.check_cancelled,
                        on_segment_done=make_on_done(),
                    )
                    latest_pack_version = int(
                        (batch_result or {}).get("packVersion")
                        or latest_pack_version
                    )
                    regenerated += int(
                        (batch_result or {}).get("regenerated") or 0
                    )
            else:
                for index, (digest, segment_id, _current_voice_id) in enumerate(
                    targets
                ):
                    ctx.check_cancelled()
                    result = await worker.regenerate_segment(
                        book_hash=book_hash,
                        content_digest=digest,
                        segment_id=segment_id,
                        speaker=character_name,
                        voice_id=voice_id,
                        emotion=None,
                    )
                    latest_pack_version = int(
                        (result or {}).get("packVersion") or latest_pack_version
                    )
                    regenerated += 1
                    ctx.update(
                        current=index + 1,
                        total=total,
                        message=(
                            f"Regenerated {character_name} segment {segment_id}"
                        ),
                    )
            return {
                "bookHash": book_hash,
                "character": character_name,
                "voiceId": voice_id,
                "regenerated": regenerated,
                "packVersion": latest_pack_version,
                "affectedSegments": affected_segments,
                "affectedDigests": affected_digests,
                "skipped": skipped,
            }

        return manager.submit(
            "cast_regen_all",
            runner,
            exclusive_inference=True,
            total=len(targets),
            message=f"Regenerating cast: {character_name}",
            dedupe_key=(
                f"cast_regen_all:{book_hash}:{character_name}:"
                f"{scope}:{content_digest}"
            ),
        )

    # ------------------------------------------------------------------
    # 12b. Cast sample line lookup
    # ------------------------------------------------------------------
    @router.get("/books/{book_hash}/cast/{character_name}/sample-line")
    async def cast_sample_line(
        request: Request, book_hash: str, character_name: str
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        cast_store: CastStore = state.cast_store
        try:
            book_hash = pack_store.validate_book_hash(book_hash)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        char_name = _text(character_name)
        if not char_name:
            raise HTTPException(status_code=400, detail="character_name is required")

        match_names, _entries = _cast_match_names(
            cast_store, book_hash, char_name
        )

        def scan() -> dict[str, Any]:
            candidates = _cast_line_candidates(
                pack_store, book_hash, match_names
            )
            if not candidates:
                return {"line": "", "contentDigest": None}
            digest, line = candidates[0]
            return {"line": line["text"], "contentDigest": digest}

        return await asyncio.to_thread(scan)

    # ------------------------------------------------------------------
    # 12d. Instant cast / narrator lock toggle
    # ------------------------------------------------------------------
    @router.patch("/books/{book_hash}/cast/{character_name}/lock")
    async def set_cast_lock(
        request: Request,
        book_hash: str,
        character_name: str,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        cast_store: CastStore = state.cast_store
        voice_store: VoiceStore = state.voice_store
        try:
            book_hash = pack_store.validate_book_hash(book_hash)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        char_name = _text(character_name)
        if not char_name:
            raise HTTPException(status_code=400, detail="character_name is required")
        if not isinstance(payload, dict) or "locked" not in payload:
            raise HTTPException(status_code=400, detail="locked is required")
        locked = payload.get("locked")
        if not isinstance(locked, bool):
            raise HTTPException(status_code=400, detail="locked must be a boolean")

        req_voice_id = _text(payload.get("voiceId") or payload.get("voice_id"))
        req_voice_name = _text(payload.get("voiceName") or payload.get("voice_name"))
        preferred_digest = _text(payload.get("contentDigest")).lower()
        if preferred_digest:
            try:
                preferred_digest = pack_store.validate_content_digest(
                    preferred_digest
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        if char_name == "旁白":
            saved_narrator = cast_store.load_narrator(book_hash)
            saved_id = _text(saved_narrator.voice_id) if saved_narrator else ""
            saved_name = (
                _text(saved_narrator.voiceName) if saved_narrator else ""
            )
            inferred_id = ""
            inferred_name = ""
            if not req_voice_id and not saved_id:
                inferred_id, inferred_name = (
                    _infer_character_voice_from_manifests(
                        pack_store,
                        book_hash,
                        {"旁白"},
                        preferred_digest,
                        is_narrator=True,
                    )
                )
            voice_id = req_voice_id or saved_id or inferred_id
            if locked and not voice_id:
                raise HTTPException(
                    status_code=400, detail="请先为旁白选择音色"
                )
            voice_name = (
                _resolve_voice_name(
                    voice_store,
                    voice_id,
                    fallback=req_voice_name or saved_name or inferred_name,
                )
                if voice_id
                else ""
            )
            cast_store.save_narrator(
                book_hash,
                NarratorBinding(
                    voice_id=voice_id,
                    voiceName=voice_name,
                    lockedByUser=locked,
                ),
            )
            pack_store.invalidate_pending_plans(book_hash)
            return {
                "status": "ok",
                "character": {
                    "name": "旁白",
                    "voice_id": voice_id,
                    "voiceName": voice_name,
                    "lockedByUser": locked,
                    "isNarrator": True,
                    "isEphemeral": False,
                },
            }

        match_names, cast_entries = _cast_match_names(
            cast_store, book_hash, char_name
        )
        cast_entry = next(
            (
                entry
                for entry in cast_entries
                if entry.name == char_name
                or char_name in (entry.aliases or [])
            ),
            None,
        )
        if cast_entry is not None:
            inferred_id = ""
            inferred_name = ""
            if not req_voice_id and not _text(cast_entry.voice_id) and locked:
                inferred_id, inferred_name = (
                    _infer_character_voice_from_manifests(
                        pack_store,
                        book_hash,
                        match_names,
                        preferred_digest,
                        is_narrator=False,
                    )
                )
            voice_id = req_voice_id or _text(cast_entry.voice_id) or inferred_id
            if locked and not voice_id:
                raise HTTPException(
                    status_code=400,
                    detail=f"No voice bound to character: {char_name}",
                )
            if voice_id:
                cast_entry.voice_id = voice_id
                cast_entry.voiceName = _resolve_voice_name(
                    voice_store,
                    voice_id,
                    fallback=req_voice_name
                    or _text(cast_entry.voiceName)
                    or inferred_name,
                )
            cast_entry.lockedByUser = locked
            cast_store.save_cast(book_hash, cast_entries)
            pack_store.invalidate_pending_plans(book_hash)
            return {
                "status": "ok",
                "character": {
                    "name": cast_entry.name,
                    "voice_id": _text(cast_entry.voice_id),
                    "voiceName": _text(cast_entry.voiceName),
                    "lockedByUser": locked,
                    "isNarrator": False,
                    "isEphemeral": False,
                },
            }

        # Ephemeral character not yet in cast_entries.
        inferred_id, inferred_name = _infer_character_voice_from_manifests(
            pack_store,
            book_hash,
            match_names,
            preferred_digest,
            is_narrator=False,
        )
        voice_id = req_voice_id or inferred_id
        voice_name = (
            _resolve_voice_name(
                voice_store,
                voice_id,
                fallback=req_voice_name or inferred_name,
            )
            if voice_id
            else ""
        )
        if not locked:
            return {
                "status": "ok",
                "character": {
                    "name": char_name,
                    "voice_id": voice_id,
                    "voiceName": voice_name,
                    "lockedByUser": False,
                    "isNarrator": False,
                    "isEphemeral": True,
                },
            }
        if not voice_id:
            raise HTTPException(
                status_code=400,
                detail=f"No voice bound to character: {char_name}",
            )
        cast_entries.append(
            CastEntry(
                name=char_name,
                voice_id=voice_id,
                voiceName=voice_name,
                lockedByUser=True,
            )
        )
        cast_store.save_cast(book_hash, cast_entries)
        pack_store.invalidate_pending_plans(book_hash)
        return {
            "status": "ok",
            "character": {
                "name": char_name,
                "voice_id": voice_id,
                "voiceName": voice_name,
                "lockedByUser": True,
                "isNarrator": False,
                "isEphemeral": False,
            },
        }

    # ------------------------------------------------------------------
    # 12c. Cast voice recommendations
    # ------------------------------------------------------------------
    @router.get("/books/{book_hash}/cast/{character_name}/recommendations")
    async def cast_recommendations(
        request: Request,
        book_hash: str,
        character_name: str,
        content_digest: str = "",
        limit: int = 6,
        include_registry: bool = Query(default=True),
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        cast_store: CastStore = state.cast_store
        voice_store: VoiceStore = state.voice_store
        provider = getattr(state, "provider", None)
        try:
            book_hash = pack_store.validate_book_hash(book_hash)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        char_name = _text(character_name)
        if not char_name:
            raise HTTPException(status_code=400, detail="character_name is required")
        limit = max(1, min(int(limit), 20))

        match_names, entries = _cast_match_names(cast_store, book_hash, char_name)
        cast_entry = next(
            (
                entry
                for entry in entries
                if entry.name == char_name or char_name in (entry.aliases or [])
            ),
            None,
        )
        is_narrator = char_name == "旁白"
        is_ephemeral = cast_entry is None and not is_narrator

        ready_rows = [
            row
            for row in pack_store.get_book_chapters(book_hash)
            if str(row.get("status") or "") == "ready"
        ][:20]
        target_digest = _text(content_digest).lower()
        if not target_digest and ready_rows:
            target_digest = _text(ready_rows[0].get("content_digest")).lower()

        def scan() -> tuple[
            list[dict[str, str]], dict[str, list[str]], str, str
        ]:
            def load(digest: str) -> dict[str, Any] | None:
                if not digest:
                    return None
                try:
                    manifest = pack_store.load_manifest(book_hash, digest)
                except ValueError:
                    return None
                return manifest if isinstance(manifest, dict) else None

            target_manifest = load(target_digest)
            chapter_used_voices: dict[str, list[str]] = {}
            if target_manifest is not None:
                for segment in target_manifest.get("segments") or []:
                    if not isinstance(segment, dict):
                        continue
                    voice_id = _text(
                        segment.get("voiceId") or segment.get("voice_id")
                    )
                    if not voice_id:
                        continue
                    speaker = _text(segment.get("speaker"))
                    names = chapter_used_voices.setdefault(voice_id, [])
                    if speaker and speaker not in names:
                        names.append(speaker)

            candidates = _cast_line_candidates(
                pack_store, book_hash, match_names, content_digest=target_digest
            )
            sample_lines = _preferred_cast_lines(candidates)
            if not sample_lines:
                sample_lines = [
                    {
                        "segmentId": "",
                        "text": _DEFAULT_AUDITION_LINE,
                        "emotion": "",
                    }
                ]

            inferred_voice_id = ""
            inferred_voice_name = ""
            ordered: list[str] = []
            if target_digest:
                ordered.append(target_digest)
            for row in ready_rows:
                digest = _text(row.get("content_digest")).lower()
                if digest and digest not in ordered:
                    ordered.append(digest)
            for digest in ordered:
                manifest = target_manifest if digest == target_digest else load(digest)
                if manifest is None:
                    continue
                for segment in manifest.get("segments") or []:
                    if not isinstance(segment, dict):
                        continue
                    speaker = str(segment.get("speaker") or "").strip()
                    if speaker not in match_names:
                        continue
                    voice_id = _text(
                        segment.get("voiceId") or segment.get("voice_id")
                    )
                    if not voice_id:
                        continue
                    inferred_voice_id = voice_id
                    inferred_voice_name = _text(
                        segment.get("voiceName")
                        or segment.get("voice_name"),
                        voice_id,
                    )
                    break
                if inferred_voice_id:
                    break
            return (
                sample_lines,
                chapter_used_voices,
                inferred_voice_id,
                inferred_voice_name,
            )

        (
            sample_lines,
            chapter_used_voices,
            inferred_voice_id,
            inferred_voice_name,
        ) = await asyncio.to_thread(scan)

        server_voices: list[dict[str, Any]] = []
        if provider is not None:
            try:
                fetched = await asyncio.wait_for(
                    provider.list_voices(), timeout=1.0
                )
            except Exception:  # noqa: BLE001 - recommendations never fail on upstream
                fetched = []
            if isinstance(fetched, list):
                server_voices = [
                    dict(entry) for entry in fetched if isinstance(entry, dict)
                ]
        voices = voice_store.merge_with_server_voices(server_voices)

        # Manual casting intentionally shows both local and online voices.  The
        # online pool only ever contains compatible voices that are not on disk
        # yet; a fetch/cache failure simply leaves the local pool untouched.
        registry_urls = list(
            getattr(getattr(state, "config", None), "voice_registry_urls", None)
            or []
        )
        registry_available = bool(
            registry_urls and getattr(state, "registry_store", None) is not None
        )
        include_meta = registry_available or (
            "include_registry" in request.query_params
        )
        online_voices: list[dict[str, Any]] = []
        if include_registry:
            online_voices = await _registry_recommendation_voices(
                state, {voice.voice_id for voice in voices}
            )
        ranking_voices: list[Any] = [*voices, *online_voices]

        if is_narrator:
            narrator_binding = cast_store.load_narrator(book_hash)
            resolved_narr_id = (
                _text(narrator_binding.voice_id)
                if narrator_binding is not None
                else ""
            ) or inferred_voice_id
            resolved_narr_name = (
                _resolve_voice_name(
                    voice_store,
                    resolved_narr_id,
                    fallback=(
                        _text(narrator_binding.voiceName)
                        if narrator_binding is not None
                        else ""
                    )
                    or inferred_voice_name,
                )
                if resolved_narr_id
                else ""
            )
            character = {
                "name": "旁白",
                "gender": "U",
                "ageGroup": "adult",
                "persona": "",
                "personaTags": [],
                "timbreTags": [],
                "voice_id": resolved_narr_id,
                "voiceName": resolved_narr_name,
                "lockedByUser": bool(
                    narrator_binding is not None
                    and narrator_binding.lockedByUser
                ),
                "isEphemeral": False,
                "isNarrator": True,
            }
        elif cast_entry is not None:
            entry_voice_id = _text(cast_entry.voice_id)
            entry_voice_name = (
                _resolve_voice_name(
                    voice_store,
                    entry_voice_id,
                    fallback=_text(cast_entry.voiceName),
                )
                if entry_voice_id
                else _text(cast_entry.voiceName)
            )
            character = {
                "name": cast_entry.name,
                "gender": cast_entry.gender,
                "ageGroup": cast_entry.ageGroup,
                "persona": cast_entry.persona,
                "personaTags": list(cast_entry.personaTags),
                "timbreTags": list(cast_entry.timbreTags),
                "voice_id": entry_voice_id,
                "voiceName": entry_voice_name,
                "lockedByUser": bool(cast_entry.lockedByUser),
                "isEphemeral": False,
                "isNarrator": False,
            }
        else:
            ephem_voice_name = (
                _resolve_voice_name(
                    voice_store,
                    inferred_voice_id,
                    fallback=inferred_voice_name,
                )
                if inferred_voice_id
                else ""
            )
            character = {
                "name": char_name,
                "gender": "U",
                "ageGroup": "adult",
                "persona": "",
                "personaTags": [],
                "timbreTags": [],
                "voice_id": inferred_voice_id,
                "voiceName": ephem_voice_name,
                "lockedByUser": False,
                "isEphemeral": is_ephemeral,
                "isNarrator": False,
            }

        if is_narrator:
            recommendations = _narrator_recommendations(
                ranking_voices,
                chapter_used_voices,
                limit,
                include_meta=include_meta,
            )
        else:
            occupancy = {
                voice_id: [
                    name for name in names if name != char_name
                ]
                for voice_id, names in chapter_used_voices.items()
            }
            occupancy = {
                voice_id: names
                for voice_id, names in occupancy.items()
                if names
            }
            ranked = director.rank_voices_for_character(
                ranking_voices,
                gender=character["gender"],
                age_group=character["ageGroup"],
                persona=character["persona"],
                persona_tags=character["personaTags"],
                timbre_tags=character["timbreTags"],
                chapter_used_voices=occupancy,
                limit=limit,
            )
            recommendations = []
            for candidate in ranked:
                item = {
                    "voice_id": candidate.voice_id,
                    "name": candidate.name,
                    "score": candidate.score,
                    "reasons": list(candidate.reasons),
                    "occupiedBy": list(candidate.occupied_by),
                }
                if include_meta:
                    item.update(_recommendation_meta(candidate.voice))
                recommendations.append(item)

        return {
            "bookHash": book_hash,
            "character": character,
            "sampleLines": sample_lines,
            "chapterUsedVoices": chapter_used_voices,
            "recommendations": recommendations,
        }

    # ------------------------------------------------------------------
    # 13. Cast dirty-data audit / clean
    # ------------------------------------------------------------------
    @router.get("/casts/audit")
    async def audit_casts(request: Request) -> dict[str, Any]:
        state = request.app.state
        cast_store: CastStore = state.cast_store
        voice_store: VoiceStore = state.voice_store
        changes = clean_casts_directory(
            cast_store.casts_dir,
            apply=False,
            voices_meta=voice_store.catalog_path,
        )
        return {
            "totalFiles": len(changes),
            "issuesCount": sum(len(values) for values in changes.values()),
            "items": [
                {"file": path.name, "changes": values}
                for path, values in sorted(changes.items())
            ],
        }

    @router.post("/casts/clean")
    async def clean_casts(request: Request) -> dict[str, Any]:
        state = request.app.state
        cast_store: CastStore = state.cast_store
        voice_store: VoiceStore = state.voice_store
        changes = clean_casts_directory(
            cast_store.casts_dir,
            apply=True,
            voices_meta=voice_store.catalog_path,
        )
        return {
            "cleaned": True,
            "totalFiles": len(changes),
            "changesCount": sum(len(values) for values in changes.values()),
            "items": [
                {"file": path.name, "changes": values}
                for path, values in sorted(changes.items())
            ],
        }

    # ------------------------------------------------------------------
    # 14. Standard voices status / async bake
    # ------------------------------------------------------------------
    @router.get("/voices/defaults")
    async def default_voices(request: Request) -> dict[str, Any]:
        state = request.app.state
        voice_store: VoiceStore = state.voice_store
        provider: TtsProvider = state.provider

        merged: list[dict[str, Any]] = [
            dict(entry) for entry in voice_store.load_catalog()
        ]
        try:
            server_voices = await asyncio.wait_for(provider.list_voices(), timeout=1.0)
        except Exception:  # noqa: BLE001 - status view must never block/fail
            server_voices = []
        if isinstance(server_voices, list):
            merged.extend(
                dict(entry) for entry in server_voices if isinstance(entry, dict)
            )

        voices: list[dict[str, Any]] = []
        ready_count = 0
        for preset in DEFAULT_VOICES:
            existing = find_voice(merged, preset)
            ready = existing is not None
            ready_count += int(ready)
            voices.append(
                {
                    "voiceId": preset.voice_id,
                    "name": preset.name,
                    "gender": preset.gender,
                    "age": preset.age,
                    "description": preset.description,
                    "seed": preset.seed,
                    "sampleText": preset.sample_text,
                    "tags": list(preset.tags),
                    "isNarrator": preset.is_narrator,
                    "ready": ready,
                    "existingVoiceId": (
                        _text(existing.get("voice_id")) if existing else ""
                    ),
                }
            )
        return {
            "total": len(DEFAULT_VOICES),
            "readyCount": ready_count,
            "voices": voices,
        }

    @router.get("/voices/facets")
    async def voice_facets(
        request: Request, include_archived: bool = Query(default=False)
    ) -> dict[str, Any]:
        state = request.app.state
        voice_store: VoiceStore = state.voice_store
        provider = getattr(state, "provider", None)

        server_voices: list[dict[str, Any]] = []
        if provider is not None:
            try:
                fetched = await provider.list_voices()
            except Exception:  # noqa: BLE001 - facets must never fail
                fetched = []
            if isinstance(fetched, list):
                server_voices = [
                    dict(entry) for entry in fetched if isinstance(entry, dict)
                ]
        voices = voice_store.merge_with_server_voices(
            server_voices, include_archived=include_archived
        )
        return voice_store.get_catalog_facets(voices)

    # ------------------------------------------------------------------
    # 14b. Online voice registry (marketplace)
    # ------------------------------------------------------------------
    @router.get("/registry/voices")
    async def list_registry_voices(
        request: Request,
        refresh: bool = Query(default=False),
        pack_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
        gender: str | None = Query(default=None),
        age: str | None = Query(default=None),
        genre: str | None = Query(default=None),
        timbre: str | None = Query(default=None),
        persona: str | None = Query(default=None),
        search: str | None = Query(default=None),
    ) -> dict[str, Any]:
        state = request.app.state
        config: StudioConfig = state.config
        voice_store: VoiceStore = state.voice_store
        registry_store = getattr(state, "registry_store", None)
        if registry_store is None:
            raise HTTPException(
                status_code=503, detail="Registry store is unavailable"
            )

        fetched = await registry_store.fetch_registries(
            config.voice_registry_urls, force_refresh=refresh
        )
        voices = registry_store.diff_with_local(fetched.get("voices") or [])
        facets = voice_store.get_catalog_facets(voices)

        def _match_list(entry: dict[str, Any], key: str, wanted: str) -> bool:
            values = entry.get(key) or []
            if isinstance(values, str):
                values = [values]
            return any(
                str(value).strip().casefold() == wanted.casefold()
                for value in values
            )

        def _keep(entry: dict[str, Any]) -> bool:
            if pack_id and not (
                pack_id in (entry.get("pack_ids") or [])
                or entry.get("pack_name") == pack_id
            ):
                return False
            entry_status = _text(entry.get("status"))
            if status and status.lower() != "all" and entry_status != status:
                return False
            if gender and _text(entry.get("gender")).casefold() != gender.casefold():
                return False
            if age and _text(entry.get("age")).casefold() != age.casefold():
                return False
            if genre and not _match_list(entry, "genres", genre):
                return False
            if timbre and not _match_list(entry, "timbre_tags", timbre):
                return False
            if persona and not _match_list(entry, "persona_tags", persona):
                return False
            if search:
                needle = search.casefold()
                haystack = [
                    entry.get("voice_id"),
                    entry.get("name"),
                    entry.get("description"),
                    entry.get("pack_name"),
                    *(entry.get("tags") or []),
                    *(entry.get("genres") or []),
                    *(entry.get("timbre_tags") or []),
                    *(entry.get("persona_tags") or []),
                ]
                if not any(needle in str(value or "").casefold() for value in haystack):
                    return False
            return True

        filtered = [entry for entry in voices if _keep(entry)]
        reloader = getattr(state, "engine_reloader", None)
        return {
            "voices": filtered,
            "packs": fetched.get("packs") or [],
            "facets": facets,
            "update_count": sum(
                1 for entry in voices if entry.get("status") == "update_available"
            ),
            "installed_count": sum(
                1
                for entry in voices
                if entry.get("status") in {"installed", "update_available"}
            ),
            "total_count": len(voices),
            "compatible": bool(fetched.get("compatible", True)),
            "engine_compat": fetched.get("engine_compat") or "",
            "source_errors": fetched.get("source_errors") or [],
            "can_auto_restart": bool(
                reloader.can_auto_restart() if reloader is not None else False
            ),
            "updated_at": fetched.get("updated_at") or "",
        }

    @router.get("/registry/voices/{voice_id}/sample")
    async def registry_voice_sample(request: Request, voice_id: str) -> Response:
        state = request.app.state
        config: StudioConfig = state.config
        voice_store: VoiceStore = state.voice_store
        registry_store = getattr(state, "registry_store", None)
        if registry_store is None:
            raise HTTPException(
                status_code=503, detail="Registry store is unavailable"
            )
        if not voice_store.is_safe_voice_id(voice_id):
            raise HTTPException(status_code=404, detail="Sample not found")
        data = await registry_store.get_or_fetch_sample_opus(
            voice_id, urls=config.voice_registry_urls
        )
        if not data:
            raise HTTPException(status_code=404, detail="Sample not found")
        return Response(
            content=data,
            media_type="audio/ogg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.post("/registry/install")
    async def install_registry_voices(
        request: Request, payload: dict[str, Any] | None = Body(default=None)
    ) -> dict[str, Any]:
        state = request.app.state
        config: StudioConfig = state.config
        registry_store = getattr(state, "registry_store", None)
        if registry_store is None:
            raise HTTPException(
                status_code=503, detail="Registry store is unavailable"
            )
        supervisor = _supervisor(request)
        body = payload or {}

        requested_ids = [
            _text(voice_id)
            for voice_id in (body.get("voiceIds") or [])
            if _text(voice_id)
        ]
        pack_id = _text(body.get("packId"))
        sync_all = _coerce_bool(body.get("syncAll"), default=False)
        updates_only = _coerce_bool(body.get("updatesOnly"), default=False)
        raw_auto_restart = body.get("autoRestart")
        auto_restart = (
            bool(config.auto_restart_engine_on_voice_install)
            if raw_auto_restart is None
            else _coerce_bool(raw_auto_restart, default=False)
        )

        fetched = await registry_store.fetch_registries(
            config.voice_registry_urls
        )
        diff = registry_store.diff_with_local(fetched.get("voices") or [])
        if requested_ids:
            target_ids = list(dict.fromkeys(requested_ids))
        else:
            candidates = list(diff)
            if pack_id:
                candidates = [
                    entry
                    for entry in candidates
                    if pack_id in (entry.get("pack_ids") or [])
                    or entry.get("pack_name") == pack_id
                ]
            if updates_only:
                candidates = [
                    entry
                    for entry in candidates
                    if entry.get("status") == "update_available"
                ]
            elif sync_all:
                candidates = [
                    entry
                    for entry in candidates
                    if entry.get("status") in {"not_installed", "update_available"}
                ]
            target_ids = list(
                dict.fromkeys(
                    _text(entry.get("voice_id")) for entry in candidates
                )
            )
            target_ids = [voice_id for voice_id in target_ids if voice_id]

        async def runner(ctx: TaskContext) -> dict[str, Any]:
            def on_progress(current: int, total: int, voice_id: str) -> None:
                ctx.update(
                    current=current,
                    total=total,
                    message=f"Installing voice {voice_id}",
                )

            result = await registry_store.install_voices(
                target_ids,
                urls=config.voice_registry_urls,
                on_progress=on_progress,
                is_cancelled=ctx.is_cancelled,
            )
            if result.get("needs_restart"):
                if supervisor is not None:
                    supervisor.mark_voices_changed()
                reloader = getattr(state, "engine_reloader", None)
                if (
                    auto_restart
                    and reloader is not None
                    and reloader.can_auto_restart()
                ):
                    installed = list(result.get("installed") or [])
                    updated = list(result.get("updated") or [])
                    ctx.update(message="Restarting engine to load new voices")
                    result["restart"] = await reloader.graceful_restart(
                        wait_ready=True,
                        expected_voice_ids=installed + updated,
                    )
            return result

        return state.task_manager.submit(
            "registry_install",
            runner,
            exclusive_inference=False,
            total=len(target_ids),
            message="Downloading registry voices",
            dedupe_key="registry_install",
        )

    @router.post("/voices/archive-batch")
    async def archive_voices_batch(
        request: Request, payload: dict[str, Any] | None = Body(default=None)
    ) -> dict[str, Any]:
        state = request.app.state
        voice_store: VoiceStore = state.voice_store
        body = payload or {}

        archived = _coerce_bool(body.get("archived"), default=True)
        archive_defaults = _coerce_bool(
            body.get("archiveDefaultPresets"), default=False
        )
        target_ids = [
            _text(voice_id)
            for voice_id in (body.get("voiceIds") or [])
            if _text(voice_id)
        ]
        if archive_defaults:
            target_ids.extend(preset.voice_id for preset in DEFAULT_VOICES)
            target_ids.extend(
                _text(entry.get("voice_id"))
                for entry in voice_store.load_catalog()
                if _text(entry.get("source")).casefold() == "preset"
            )
        updated = voice_store.set_archived(target_ids, archived)
        return {
            "updated": updated,
            "count": len(updated),
            "archived": archived,
        }

    @router.post("/voices/import-pack")
    async def import_voice_pack(request: Request) -> dict[str, Any]:
        state = request.app.state
        voice_store: VoiceStore = state.voice_store
        provider = getattr(state, "provider", None)
        config: StudioConfig = state.config
        manager: DesktopTaskManager = state.task_manager
        supervisor = _supervisor(request)

        upload_bytes: bytes | None = None
        pack_path: Path | None = None
        if _content_type(request) == "multipart/form-data":
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise HTTPException(
                    status_code=400, detail="file upload is required"
                )
            upload_bytes = await upload.read()
            if not upload_bytes:
                raise HTTPException(
                    status_code=400, detail="file upload is empty"
                )
            force = _coerce_bool(form.get("force"), default=False)
        else:
            body = await _request_payload(request)
            raw_path = _text(body.get("packPath"))
            if not raw_path:
                raise HTTPException(status_code=400, detail="packPath is required")
            pack_path = Path(raw_path).expanduser()
            if not pack_path.exists():
                raise HTTPException(
                    status_code=400, detail="packPath does not exist"
                )
            force = _coerce_bool(body.get("force"), default=False)

        async def runner(ctx: TaskContext) -> dict[str, Any]:
            temp_dir: Path | None = None
            try:
                if upload_bytes is not None:
                    temp_dir = Path(
                        tempfile.mkdtemp(prefix="breeze_voice_pack_upload_")
                    )
                    source = temp_dir / "pack.zip"
                    await asyncio.to_thread(source.write_bytes, upload_bytes)
                else:
                    source = pack_path
                result = await voice_pack_importer.import_voice_pack(
                    source,
                    voice_store=voice_store,
                    provider=provider,
                    force=force,
                    ffmpeg_bin=config.ffmpeg_bin,
                    on_progress=lambda current, total, message: ctx.update(
                        current=current, total=total, message=message
                    ),
                    is_cancelled=ctx.is_cancelled,
                )
            finally:
                if temp_dir is not None:
                    await asyncio.to_thread(
                        shutil.rmtree, temp_dir, ignore_errors=True
                    )
            if result.get("imported", 0) > 0 and supervisor is not None:
                supervisor.mark_voices_changed()
            return result

        return manager.submit(
            "import_voice_pack",
            runner,
            exclusive_inference=True,
            message="Importing voice pack",
            dedupe_key="import_voice_pack",
        )

    @router.post("/voices/defaults/bake")
    async def bake_default_voices(
        request: Request, payload: dict[str, Any] | None = Body(default=None)
    ) -> dict[str, Any]:
        state = request.app.state
        provider: TtsProvider = state.provider
        voice_store: VoiceStore = state.voice_store
        config: StudioConfig = state.config
        manager: DesktopTaskManager = state.task_manager
        supervisor = _supervisor(request)
        body = payload or {}

        requested = body.get("voiceIds")
        if isinstance(requested, list) and requested:
            wanted = {_text(voice_id) for voice_id in requested if _text(voice_id)}
            selected = [
                preset for preset in DEFAULT_VOICES if preset.voice_id in wanted
            ]
        else:
            selected = list(DEFAULT_VOICES)
        force = _coerce_bool(body.get("force"), default=False)
        overrides = _validate_bake_overrides(body.get("overrides"))

        async def runner(ctx: TaskContext) -> dict[str, Any]:
            known = [dict(entry) for entry in voice_store.load_catalog()]
            baked = 0
            skipped = 0
            total = len(selected)
            for index, preset in enumerate(selected):
                ctx.check_cancelled()
                if not force and find_voice(known, preset) is not None:
                    skipped += 1
                    ctx.update(
                        current=index + 1,
                        total=total,
                        message=f"Skipped existing voice: {preset.name}",
                    )
                    continue
                override = overrides.get(preset.voice_id) or {}
                description = override.get("description", preset.description)
                sample_text = override.get("sampleText", preset.sample_text)
                seed = override.get("seed", preset.seed)
                cfg_scale = override.get("cfgScale", config.default_design_cfg)
                raw = await provider.synthesize_design_pcm(
                    text=sample_text,
                    voice_description=description,
                    cfg_scale=cfg_scale,
                    seed=seed,
                )
                pcm, rate = strip_wav_header_if_needed(raw, SAMPLE_RATE)
                wav = pcm_to_wav_bytes(pcm, rate)
                voice_id = (
                    preset.voice_id
                    if voice_store.is_safe_voice_id(preset.voice_id)
                    else voice_store.generate_char_voice_id()
                )
                registered = await provider.register_voice(
                    name=preset.name,
                    ref_audio_wav=wav,
                    ref_text=sample_text,
                    description=description,
                    metadata={
                        "voice_id": voice_id,
                        "voice_type": "personal",
                        "gender": preset.gender,
                        "age": preset.age,
                        "cfg_scale": str(cfg_scale),
                        "seed": str(seed),
                    },
                )
                upstream_id = _text(
                    (registered or {}).get("voice_id")
                    or (registered or {}).get("id")
                )
                if upstream_id and voice_store.is_safe_voice_id(upstream_id):
                    voice_id = upstream_id
                extra: dict[str, Any] = {
                    "language": preset.language,
                    "category": preset.category,
                    "source": "preset",
                }
                if "cfgScale" in override:
                    extra["default_cfg"] = cfg_scale
                saved = voice_store.save_voice_metadata(
                    voice_id=voice_id,
                    name=preset.name,
                    description=description,
                    voice_type="personal",
                    gender=preset.gender,
                    age=preset.age,
                    sample_text=sample_text,
                    tags=list(preset.tags),
                    is_narrator=preset.is_narrator,
                    **extra,
                )
                # A missing sample cache must never block the saved voice.
                try:
                    opus = await asyncio.to_thread(
                        postprocess_pcm_to_opus,
                        pcm,
                        rate,
                        ffmpeg_bin=config.ffmpeg_bin,
                    )
                    voice_store.write_sample_opus(voice_id, opus)
                except Exception:  # noqa: BLE001 - sample cache is best effort
                    pass
                known.append(dict(saved))
                baked += 1
                ctx.update(
                    current=index + 1,
                    total=total,
                    message=f"Baked voice: {preset.name}",
                )
            if baked and supervisor is not None:
                supervisor.mark_voices_changed()
            return {
                "total": total,
                "baked": baked,
                "skipped": skipped,
                "voiceIds": [preset.voice_id for preset in selected],
            }

        return manager.submit(
            "bake_voices",
            runner,
            exclusive_inference=True,
            total=len(selected),
            message="Baking default voices",
            dedupe_key="bake_voices",
        )

    # ------------------------------------------------------------------
    # 15. Personal voice clone / custom voice delete
    # ------------------------------------------------------------------
    @router.post("/voices/clone/inspect")
    async def inspect_clone_reference(request: Request) -> dict[str, Any]:
        state = request.app.state
        voice_store: VoiceStore = state.voice_store
        config: StudioConfig = state.config

        start_sec: float | None = None
        end_sec: float | None = None
        if _content_type(request) == "multipart/form-data":
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise HTTPException(
                    status_code=400, detail="file upload is required"
                )
            audio_bytes = await upload.read()
            raw_start = (
                form.get("startSec")
                if form.get("startSec") is not None
                else form.get("start_sec")
            )
            raw_end = (
                form.get("endSec")
                if form.get("endSec") is not None
                else form.get("end_sec")
            )
            try:
                start_sec = _optional_seconds(raw_start, "startSec")
                end_sec = _optional_seconds(raw_end, "endSec")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            body = await _request_payload(request)
            file_path = _text(body.get("filePath"))
            if not file_path:
                raise HTTPException(
                    status_code=400, detail="filePath is required"
                )
            try:
                audio_bytes = Path(file_path).expanduser().read_bytes()
            except FileNotFoundError as exc:
                raise HTTPException(
                    status_code=400, detail=f"Audio file not found: {file_path}"
                ) from exc
            except OSError as exc:
                raise HTTPException(
                    status_code=400, detail=f"Unable to read audio file: {exc}"
                ) from exc
            try:
                start_sec = _optional_seconds(body.get("startSec"), "startSec")
                end_sec = _optional_seconds(body.get("endSec"), "endSec")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        if not audio_bytes:
            raise HTTPException(status_code=400, detail="Audio file is empty")

        try:
            wav_bytes, original_sec, trimmed_sec = await asyncio.to_thread(
                transcode_and_trim_to_wav,
                audio_bytes,
                start_sec=start_sec,
                end_sec=end_sec,
                ffmpeg_bin=config.ffmpeg_bin,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            report = await asyncio.to_thread(inspect_reference_audio, wav_bytes)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        inspect_id = f"insp_{secrets.token_hex(6)}"
        try:
            voice_store.seed_wavs_dir.mkdir(parents=True, exist_ok=True)
            (voice_store.seed_wavs_dir / f"{inspect_id}.wav").write_bytes(
                wav_bytes
            )
        except OSError as exc:
            raise HTTPException(
                status_code=500, detail=f"Unable to store inspect audio: {exc}"
            ) from exc

        return {
            "inspectId": inspect_id,
            "originalDurationSec": original_sec,
            "trimmedDurationSec": trimmed_sec,
            "sampleRate": report["sampleRate"],
            "channels": report["channels"],
            "rmsDb": report["rmsDb"],
            "peakDb": report["peakDb"],
            "clippingRatio": report["clippingRatio"],
            "silenceRatio": report["silenceRatio"],
            "verdict": report["verdict"],
            "issues": report["issues"],
            "audioUrl": f"/api/desktop/voices/clone/inspect/{inspect_id}.wav",
        }

    @router.get("/voices/clone/inspect/{inspect_id}.wav")
    async def get_inspect_audio(request: Request, inspect_id: str) -> Response:
        voice_store: VoiceStore = request.app.state.voice_store
        path = _inspect_wav_path(voice_store, inspect_id)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Inspect audio not found")
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise HTTPException(
                status_code=404, detail=f"Unable to read inspect audio: {exc}"
            ) from exc
        return Response(
            content=content,
            media_type="audio/wav",
            headers={"Cache-Control": "no-cache"},
        )

    @router.get("/voices/clone/inspect/{inspect_path:path}")
    async def get_inspect_audio_with_path(
        request: Request, inspect_path: str
    ) -> Response:
        # Any value containing path separators is by definition an illegal ID.
        voice_store: VoiceStore = request.app.state.voice_store
        token = (
            inspect_path[: -len(".wav")]
            if inspect_path.endswith(".wav")
            else inspect_path
        )
        _inspect_wav_path(voice_store, token)
        raise HTTPException(status_code=404, detail="Inspect audio not found")

    @router.post("/voices/clone/transcribe")
    async def transcribe_inspect_audio(request: Request) -> dict[str, Any]:
        state = request.app.state
        voice_store: VoiceStore = state.voice_store
        config: StudioConfig = state.config
        body = await _request_payload(request)
        inspect_id = _text(body.get("inspectId"))
        path = _inspect_wav_path(voice_store, inspect_id)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Inspect audio not found")
        try:
            wav_bytes = path.read_bytes()
        except OSError as exc:
            raise HTTPException(
                status_code=404, detail=f"Unable to read inspect audio: {exc}"
            ) from exc

        try:
            text = await asyncio.to_thread(
                transcribe_wav_bytes,
                wav_bytes,
                model_name=config.asr_check_model,
                device=config.asr_check_device,
                compute_type=config.asr_check_compute_type,
            )
        except (ImportError, ModuleNotFoundError) as exc:
            raise HTTPException(
                status_code=501,
                detail=f"faster-whisper is not installed: {exc}",
            ) from exc
        except Exception as exc:  # noqa: BLE001 - transcription failure
            raise HTTPException(
                status_code=500, detail=f"Transcription failed: {exc}"
            ) from exc
        return {"text": str(text or ""), "model": config.asr_check_model}

    @router.post("/voices/clone")
    async def clone_voice(request: Request) -> dict[str, Any]:
        state = request.app.state
        provider: TtsProvider = state.provider
        voice_store: VoiceStore = state.voice_store
        config: StudioConfig = state.config
        supervisor = _supervisor(request)

        if _content_type(request) == "multipart/form-data":
            form = await request.form()
            upload = form.get("file")
            inspect_id = _text(
                form.get("inspectId") or form.get("inspect_id")
            )
            if upload is not None and hasattr(upload, "read"):
                wav_bytes = await upload.read()
            elif inspect_id:
                wav_bytes = _read_inspect_wav(voice_store, inspect_id)
            else:
                raise HTTPException(
                    status_code=400, detail="file upload is required"
                )
            name = _text(form.get("name"))
            ref_text = _text(form.get("refText") or form.get("ref_text"))
            voice_id = _text(form.get("voiceId") or form.get("voice_id"))
            description = _text(form.get("description"))
            gender = _text(form.get("gender"), "U")
            age = _text(form.get("age"), "adult")
            tags = _coerce_tags(form.get("tags"))
            is_narrator = _coerce_bool(form.get("isNarrator") or form.get("is_narrator"))
            language = _text(form.get("language"), "zh")
            category = _text(form.get("category"), "character")
            try:
                default_cfg = _parse_form_cfg(form.get("defaultCfg"))
                start_sec = _optional_seconds(form.get("startSec"), "startSec")
                end_sec = _optional_seconds(form.get("endSec"), "endSec")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            body = await _request_payload(request)
            name = _text(body.get("name"))
            ref_text = _text(body.get("refText"))
            voice_id = _text(body.get("voiceId"))
            description = _text(body.get("description"))
            gender = _text(body.get("gender"), "U")
            age = _text(body.get("age"), "adult")
            tags = _coerce_tags(body.get("tags"))
            is_narrator = _coerce_bool(body.get("isNarrator"))
            language = _text(body.get("language"), "zh")
            category = _text(body.get("category"), "character")
            cfg_value = (
                body.get("defaultCfg")
                if "defaultCfg" in body
                else body.get("default_cfg")
            )
            try:
                default_cfg = _require_cfg(cfg_value, field="defaultCfg")
                start_sec = _optional_seconds(body.get("startSec"), "startSec")
                end_sec = _optional_seconds(body.get("endSec"), "endSec")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            inspect_id = _text(body.get("inspectId"))
            wav_path = _text(body.get("wavPath"))
            if inspect_id:
                wav_bytes = _read_inspect_wav(voice_store, inspect_id)
            elif wav_path:
                try:
                    wav_bytes = Path(wav_path).expanduser().read_bytes()
                except FileNotFoundError as exc:
                    raise HTTPException(
                        status_code=400, detail=f"WAV file not found: {wav_path}"
                    ) from exc
                except OSError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Unable to read WAV file: {exc}",
                    ) from exc
            else:
                raise HTTPException(
                    status_code=400, detail="wavPath or inspectId is required"
                )

        wav_bytes = await _prepare_clone_audio(
            wav_bytes,
            start_sec=start_sec,
            end_sec=end_sec,
            config=config,
        )
        if not name:
            raise HTTPException(status_code=400, detail="name is required")
        if not ref_text:
            raise HTTPException(status_code=400, detail="refText is required")
        if not wav_bytes:
            raise HTTPException(status_code=400, detail="WAV file is empty")

        final_voice_id = (
            voice_id if voice_store.is_safe_voice_id(voice_id) else ""
        ) or voice_store.generate_char_voice_id()
        try:
            registered = await provider.register_voice(
                name=name,
                ref_audio_wav=wav_bytes,
                ref_text=ref_text,
                description=description,
                metadata={
                    "voice_id": final_voice_id,
                    "voice_type": "personal",
                    "gender": gender,
                    "age": age,
                },
            )
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - upstream failure
            raise HTTPException(
                status_code=502, detail=f"Voice registration failed: {exc}"
            ) from exc

        upstream_id = _text(
            (registered or {}).get("voice_id") or (registered or {}).get("id")
        )
        if upstream_id and voice_store.is_safe_voice_id(upstream_id):
            final_voice_id = upstream_id

        voice_store.save_voice_metadata(
            voice_id=final_voice_id,
            name=name,
            description=description,
            voice_type="personal",
            gender=gender,
            age=age,
            sample_text=ref_text,
            tags=tags,
            is_narrator=is_narrator,
            source="cloned",
            language=language,
            category=category,
            default_cfg=default_cfg,
        )
        try:
            pcm, rate, opus = await _encode_opus(wav_bytes, SAMPLE_RATE, config)
            voice_store.write_sample_opus(final_voice_id, opus)
        except Exception:  # noqa: BLE001 - sample cache is best effort
            pass
        if supervisor is not None:
            supervisor.mark_voices_changed()
        entry = voice_store.get_voice(final_voice_id) or {
            "voice_id": final_voice_id,
            "name": name,
        }
        return {
            "saved": True,
            "voice_id": final_voice_id,
            "name": name,
            "needs_engine_restart": True,
            "voice": _voice_profile(voice_store, entry).model_dump(),
        }

    @router.patch("/voices/{voice_id}")
    async def patch_voice(
        request: Request,
        voice_id: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        state = request.app.state
        voice_store: VoiceStore = state.voice_store
        provider: TtsProvider = state.provider
        if not voice_store.is_safe_voice_id(voice_id):
            raise HTTPException(status_code=400, detail="Invalid voice_id")

        body = payload or {}
        updates = _validate_patch_updates(body)

        entry = voice_store.get_voice(voice_id)
        if entry is None:
            upstream: dict[str, Any] | None = None
            try:
                server_voices = await asyncio.wait_for(
                    provider.list_voices(), timeout=1.0
                )
            except Exception:  # noqa: BLE001 - upstream lookup is best effort
                server_voices = []
            if isinstance(server_voices, list):
                for candidate in server_voices:
                    if not isinstance(candidate, dict):
                        continue
                    candidate_id = _text(
                        candidate.get("voice_id") or candidate.get("id")
                    )
                    if candidate_id == voice_id:
                        upstream = candidate
                        break
            if upstream is None:
                raise HTTPException(status_code=404, detail="Voice not found")
            voice_store.save_voice_metadata(
                voice_id=voice_id,
                name=_text(upstream.get("name"), voice_id),
                description=_text(upstream.get("description")),
                voice_type=_text(upstream.get("voice_type"), "personal"),
                gender=_text(upstream.get("gender"), "U"),
                age=_text(
                    upstream.get("age")
                    or upstream.get("ageGroup")
                    or upstream.get("age_group")
                ),
                tags=_coerce_tags(upstream.get("tags")),
                is_narrator=_coerce_bool(upstream.get("is_narrator")),
            )

        updated = voice_store.update_voice_metadata(voice_id, updates)
        if updated is None:
            raise HTTPException(status_code=404, detail="Voice not found")
        return {
            "updated": True,
            "voice": _voice_profile(voice_store, updated).model_dump(),
        }

    @router.get("/voices/{voice_id}/sample")
    async def voice_sample(request: Request, voice_id: str, refresh: bool = False):
        state = request.app.state
        voice_store: VoiceStore = state.voice_store
        provider: TtsProvider = state.provider
        config: StudioConfig = state.config
        if not voice_store.is_safe_voice_id(voice_id):
            raise HTTPException(status_code=400, detail="Invalid voice_id")

        if not refresh and voice_store.has_sample(voice_id):
            cached = voice_store.sample_opus_path(voice_id).read_bytes()
            return Response(
                content=cached,
                media_type="audio/ogg",
                headers={"Cache-Control": "no-cache"},
            )

        entry = voice_store.get_voice(voice_id)
        preset = _find_preset(voice_id)
        upstream: dict[str, Any] | None = None
        if entry is None and preset is None:
            try:
                server_voices = await asyncio.wait_for(
                    provider.list_voices(), timeout=1.0
                )
            except Exception:  # noqa: BLE001 - upstream lookup is best effort
                server_voices = []
            if isinstance(server_voices, list):
                for candidate in server_voices:
                    if not isinstance(candidate, dict):
                        continue
                    candidate_id = _text(
                        candidate.get("voice_id") or candidate.get("id")
                    )
                    if candidate_id == voice_id:
                        upstream = candidate
                        break
        if entry is None and preset is None and upstream is None:
            raise HTTPException(status_code=404, detail="Voice not found")

        source = entry or upstream or {}
        sample_text = (
            _text(source.get("sample_text"))
            or (_text(preset.sample_text) if preset is not None else "")
            or _DEFAULT_SAMPLE_TEXT
        )
        default_cfg = _legal_cfg(source.get("default_cfg"))

        gate = getattr(state, "gate", None)
        try:
            if gate is not None:
                async with gate.hold():
                    pcm = await provider.synthesize_pcm(
                        text=sample_text,
                        voice_id=voice_id,
                        cfg_scale=default_cfg,
                    )
            else:
                pcm = await provider.synthesize_pcm(
                    text=sample_text,
                    voice_id=voice_id,
                    cfg_scale=default_cfg,
                )
        except Exception as exc:  # noqa: BLE001 - engine unavailable
            raise HTTPException(
                status_code=503, detail=f"Voice sample synthesis failed: {exc}"
            ) from exc

        try:
            _pcm, _rate, opus = await _encode_opus(pcm, SAMPLE_RATE, config)
            voice_store.write_sample_opus(voice_id, opus)
        except Exception as exc:  # noqa: BLE001 - encoding failure
            raise HTTPException(
                status_code=500, detail=f"Voice sample encoding failed: {exc}"
            ) from exc
        return Response(
            content=opus,
            media_type="audio/ogg",
            headers={"Cache-Control": "no-cache"},
        )

    @router.post("/voices/save-preview")
    async def save_preview(request: Request) -> dict[str, Any]:
        state = request.app.state
        provider: TtsProvider = state.provider
        voice_store: VoiceStore = state.voice_store
        config: StudioConfig = state.config
        supervisor = _supervisor(request)
        body = await _request_payload(request)

        preview_id = _text(body.get("previewId"))
        name = _text(body.get("name"))
        if not preview_id:
            raise HTTPException(status_code=400, detail="previewId is required")
        if not name:
            raise HTTPException(status_code=400, detail="name is required")
        try:
            default_cfg = _require_cfg(body.get("defaultCfg"), field="defaultCfg")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            wav_bytes, info = voice_store.read_preview(preview_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Preview not found") from exc

        metadata = info.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        description = _text(body.get("description")) or _text(
            metadata.get("voice_description")
        )
        ref_text = _text(info.get("transcript"))
        gender = _text(body.get("gender")) or _text(metadata.get("gender")) or "U"
        age = _text(body.get("age")) or _text(metadata.get("age")) or "adult"
        language = _text(body.get("language"), "zh")
        category = _text(body.get("category"), "character")
        tags = _coerce_tags(body.get("tags"))
        is_narrator = _coerce_bool(body.get("isNarrator"))

        voice_id = voice_store.generate_char_voice_id()
        register_metadata: dict[str, str] = {
            "voice_id": voice_id,
            "voice_type": "personal",
            "preview_id": preview_id,
            "gender": gender,
            "age": age,
        }
        guidance = metadata.get("guidance_scale")
        if guidance is not None:
            register_metadata["cfg_scale"] = str(guidance)
        seed = metadata.get("seed")
        if seed is not None:
            register_metadata["seed"] = str(seed)
        try:
            registered = await provider.register_voice(
                name=name,
                ref_audio_wav=wav_bytes,
                ref_text=ref_text,
                description=description,
                metadata=register_metadata,
            )
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - upstream failure
            raise HTTPException(
                status_code=502, detail=f"Voice registration failed: {exc}"
            ) from exc

        upstream_id = _text(
            (registered or {}).get("voice_id") or (registered or {}).get("id")
        )
        if upstream_id and voice_store.is_safe_voice_id(upstream_id):
            voice_id = upstream_id

        entry = voice_store.save_voice_metadata(
            voice_id=voice_id,
            name=name,
            description=description,
            voice_type="personal",
            gender=gender,
            age=age,
            sample_text=ref_text,
            tags=tags,
            is_narrator=is_narrator,
            preview_id=preview_id,
            source="designed",
            language=language,
            category=category,
            default_cfg=default_cfg,
        )
        try:
            _pcm, _rate, opus = await _encode_opus(wav_bytes, SAMPLE_RATE, config)
            voice_store.write_sample_opus(voice_id, opus)
        except Exception:  # noqa: BLE001 - sample cache is best effort
            pass
        if supervisor is not None:
            supervisor.mark_voices_changed()
        profile = _voice_profile(voice_store, voice_store.get_voice(voice_id) or entry)
        return {
            "saved": True,
            "voice_id": voice_id,
            "name": name,
            "needs_engine_restart": True,
            "voice": profile.model_dump(),
        }

    @router.post("/books/{book_hash}/cast/{character_name}/analyze-persona")
    async def analyze_persona(request: Request, book_hash: str, character_name: str) -> dict[str, Any]:
        state = request.app.state
        char_name = _text(character_name)
        if not char_name:
            raise HTTPException(status_code=400, detail="character_name is required")
        try:
            book_hash = state.pack_store.validate_book_hash(book_hash)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        match_names, entries = _cast_match_names(state.cast_store, book_hash, char_name)
        cast_entry = next((entry for entry in entries if entry.name == char_name
                           or char_name in (entry.aliases or [])), None)
        candidates = await asyncio.to_thread(
            _cast_line_candidates, state.pack_store, book_hash, match_names)
        return await analyze_character_for_voice_design(
            char_name, cast_entry=cast_entry,
            sample_lines=_preferred_cast_lines(candidates, limit=6), config=state.config)

    @router.post("/books/{book_hash}/cast/{character_name}/design-by-persona")
    async def design_by_persona(request: Request, book_hash: str, character_name: str) -> dict[str, Any]:
        state = request.app.state
        char_name = _text(character_name)
        if not char_name:
            raise HTTPException(status_code=400, detail="character_name is required")
        try:
            book_hash = state.pack_store.validate_book_hash(book_hash)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        body = await _request_payload(request)
        voice_description = _text(body.get("voiceDescription"))
        sample_text = _text(body.get("sampleText"))
        analysis: dict[str, Any] = {}
        if not voice_description or not sample_text:
            match_names, entries = _cast_match_names(state.cast_store, book_hash, char_name)
            cast_entry = next((entry for entry in entries if entry.name == char_name
                               or char_name in (entry.aliases or [])), None)
            candidates = await asyncio.to_thread(
                _cast_line_candidates, state.pack_store, book_hash, match_names)
            analysis = await analyze_character_for_voice_design(
                char_name, cast_entry=cast_entry,
                sample_lines=_preferred_cast_lines(candidates, limit=6), config=state.config)
            voice_description = voice_description or analysis["voiceDescription"]
            sample_text = sample_text or analysis["sampleText"]
        gender = _text(body.get("gender")).upper()
        if gender not in _VALID_GENDERS:
            gender = _text(analysis.get("gender"), "U")
        if gender not in _VALID_GENDERS:
            gender = "U"
        age = _text(body.get("age")) or _text(analysis.get("age"), "adult")
        try:
            count = int(body.get("count", 3))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="count must be an integer") from exc
        count = max(1, min(count, 4))
        cfg_scale = _legal_cfg(body.get("cfgScale")) or 3.8
        brief = {
            "suggestedName": _text(body.get("suggestedName"))
            or _text(analysis.get("suggestedName"), char_name),
            "voiceDescription": voice_description, "sampleText": sample_text,
            "gender": gender, "age": age,
            "timbreTags": _coerce_tags(body.get("timbreTags"))
            or _coerce_tags(analysis.get("timbreTags")),
            "personaTags": _coerce_tags(body.get("personaTags"))
            or _coerce_tags(analysis.get("personaTags")),
            "genres": _coerce_tags(body.get("genres")) or _coerce_tags(analysis.get("genres")),
            "rationale": _text(analysis.get("rationale")),
            "usedLlm": bool(analysis.get("usedLlm")),
        }

        async def render() -> list[dict[str, Any]]:
            return await generate_persona_voice_candidates(
                state.provider, state.voice_store, voice_description=voice_description,
                sample_text=sample_text, gender=gender, age=age, count=count, cfg_scale=cfg_scale)

        gate = getattr(state, "gate", None)
        try:
            if gate is not None:
                async with gate.hold():
                    candidates = await render()
            else:
                candidates = await render()
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"characterName": char_name, "brief": brief, "candidates": candidates}

    @router.get("/voices/previews/{preview_id}/audio")
    async def preview_audio(request: Request, preview_id: str) -> Response:
        voice_store: VoiceStore = request.app.state.voice_store
        if not voice_store.is_valid_preview_id(preview_id):
            raise HTTPException(status_code=400, detail="Invalid preview id")
        try:
            wav_bytes, _info = voice_store.read_preview(preview_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Preview not found") from exc
        return Response(content=wav_bytes, media_type="audio/wav",
                        headers={"Cache-Control": "no-store"})

    @router.post("/voices/audition-batch")
    async def audition_batch(request: Request) -> dict[str, Any]:
        state = request.app.state
        provider: TtsProvider = state.provider
        voice_store: VoiceStore = state.voice_store
        config: StudioConfig = state.config
        body = await _request_payload(request)
        raw_apply_tempo = body.get("applyTempo", True)
        if not isinstance(raw_apply_tempo, bool):
            raise HTTPException(
                status_code=400, detail="applyTempo must be a boolean"
            )
        resolved_tempo = (
            float(getattr(config, "output_tempo", 1.0) or 1.0)
            if raw_apply_tempo
            else 1.0
        )

        raw_ids = body.get("voiceIds")
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 4:
            raise HTTPException(
                status_code=400, detail="voiceIds must contain 1 to 4 voices"
            )
        voice_ids: list[str] = []
        for raw_id in raw_ids:
            candidate = _text(raw_id)
            if not candidate or not voice_store.is_safe_voice_id(candidate):
                raise HTTPException(status_code=400, detail="Invalid voice_id")
            voice_ids.append(candidate)

        text = _text(body.get("text"))
        if not text:
            raise HTTPException(status_code=400, detail="text is required")
        raw_instruction = body.get("instruction")
        if raw_instruction is not None and not isinstance(raw_instruction, str):
            raise HTTPException(
                status_code=400, detail="instruction must be a string"
            )
        instruction = raw_instruction or ""
        try:
            cfg_scale = _require_cfg(body.get("cfgScale"), field="cfgScale")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raw_seed = body.get("seed")
        if raw_seed is not None and (
            isinstance(raw_seed, bool) or not isinstance(raw_seed, int)
        ):
            raise HTTPException(status_code=400, detail="seed must be an integer")
        seed = raw_seed

        gate = getattr(state, "gate", None)

        async def synthesize_all() -> list[bytes]:
            chunks: list[bytes] = []
            for vid in voice_ids:
                chunks.append(
                    await provider.synthesize_pcm(
                        text=text,
                        voice_id=vid,
                        instruction=instruction,
                        cfg_scale=cfg_scale,
                        seed=seed,
                    )
                )
            return chunks

        try:
            if gate is not None:
                async with gate.hold():
                    pcm_chunks = await synthesize_all()
            else:
                pcm_chunks = await synthesize_all()
        except Exception as exc:  # noqa: BLE001 - upstream failure
            raise HTTPException(
                status_code=502, detail=f"Audition synthesis failed: {exc}"
            ) from exc

        items: list[dict[str, Any]] = []
        for vid, pcm in zip(voice_ids, pcm_chunks):
            try:
                raw_pcm, rate, opus = await _encode_opus(
                    pcm, SAMPLE_RATE, config, tempo=resolved_tempo
                )
            except Exception as exc:  # noqa: BLE001 - postprocessing failure
                raise HTTPException(
                    status_code=500, detail=f"Audition encoding failed: {exc}"
                ) from exc
            duration_ms = ogg_opus_duration_ms(opus)
            if duration_ms is None:
                duration_ms = pcm_duration_ms(raw_pcm, rate)
            items.append(
                {
                    "voiceId": vid,
                    "durationMs": duration_ms,
                    "audioBase64": base64.b64encode(opus).decode("ascii"),
                    "mimeType": "audio/ogg",
                }
            )
        return {"items": items}

    @router.delete("/voices/{voice_id}")
    async def delete_voice(request: Request, voice_id: str) -> dict[str, Any]:
        voice_store: VoiceStore = request.app.state.voice_store
        supervisor = _supervisor(request)
        try:
            removed = voice_store.delete_voice(voice_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not removed:
            raise HTTPException(status_code=404, detail="Voice not found")
        if supervisor is not None:
            supervisor.mark_voices_changed()
        return {
            "deleted": True,
            "voice_id": voice_id,
            "needs_engine_restart": True,
        }

    # ------------------------------------------------------------------
    # 20. Playground synthesis (single voice / dialogue)
    # ------------------------------------------------------------------
    @router.post("/playground/synthesize")
    async def playground_synthesize(request: Request) -> dict[str, Any]:
        state = request.app.state
        provider: TtsProvider = state.provider
        voice_store: VoiceStore = state.voice_store
        config: StudioConfig = state.config
        body = await _request_payload(request)
        raw_apply_tempo = body.get("applyTempo", True)
        if not isinstance(raw_apply_tempo, bool):
            raise HTTPException(
                status_code=400, detail="applyTempo must be a boolean"
            )
        resolved_tempo = (
            float(getattr(config, "output_tempo", 1.0) or 1.0)
            if raw_apply_tempo
            else 1.0
        )

        voice_id = _text(body.get("voiceId"))
        if not voice_store.is_safe_voice_id(voice_id):
            raise HTTPException(status_code=400, detail="Invalid voiceId")
        text = _text(body.get("text"))
        if not text:
            raise HTTPException(status_code=400, detail="text is required")
        instruction = _text(body.get("instruction"))
        try:
            cfg_scale = _require_cfg(body.get("cfgScale"), field="cfgScale")
            seed = _optional_seed(body.get("seed"))
            fmt = _playground_format(body.get("format"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        gate = getattr(state, "gate", None)
        try:
            if gate is not None:
                async with gate.hold():
                    pcm = await provider.synthesize_pcm(
                        text=text,
                        voice_id=voice_id,
                        instruction=instruction,
                        cfg_scale=cfg_scale,
                        seed=seed,
                    )
            else:
                pcm = await provider.synthesize_pcm(
                    text=text,
                    voice_id=voice_id,
                    instruction=instruction,
                    cfg_scale=cfg_scale,
                    seed=seed,
                )
        except Exception as exc:  # noqa: BLE001 - upstream failure
            raise HTTPException(
                status_code=502, detail=f"Synthesis failed: {exc}"
            ) from exc

        raw_pcm, rate = strip_wav_header_if_needed(pcm, SAMPLE_RATE)
        if not raw_pcm:
            raise HTTPException(
                status_code=502, detail="Synthesis returned empty audio"
            )
        duration_ms = pcm_duration_ms(raw_pcm, rate)
        try:
            encoded, mime_type = await asyncio.to_thread(
                encode_pcm_to_format,
                raw_pcm,
                fmt=fmt,
                sample_rate=rate,
                ffmpeg_bin=config.ffmpeg_bin,
                tempo=resolved_tempo,
            )
        except Exception as exc:  # noqa: BLE001 - encoding failure
            raise HTTPException(
                status_code=500, detail=f"Audio encoding failed: {exc}"
            ) from exc
        if fmt == "opus":
            opus_duration = ogg_opus_duration_ms(encoded)
            if opus_duration is not None:
                duration_ms = opus_duration

        return {
            "audioBase64": base64.b64encode(encoded).decode("ascii"),
            "mimeType": mime_type,
            "durationMs": int(duration_ms),
            "seed": int(seed) if seed is not None else 0,
            "cfgScale": float(
                cfg_scale
                if cfg_scale is not None
                else config.default_dialogue_cfg
            ),
        }

    @router.post("/playground/dialogue")
    async def playground_dialogue(request: Request) -> dict[str, Any]:
        state = request.app.state
        provider: TtsProvider = state.provider
        voice_store: VoiceStore = state.voice_store
        config: StudioConfig = state.config
        body = await _request_payload(request)

        raw_lines = body.get("lines")
        if not isinstance(raw_lines, list) or not 1 <= len(raw_lines) <= _MAX_DIALOGUE_LINES:
            raise HTTPException(
                status_code=400,
                detail="lines must contain 1 to 30 entries",
            )
        try:
            fmt = _playground_format(body.get("format"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        lines: list[dict[str, Any]] = []
        try:
            for index, raw_line in enumerate(raw_lines):
                if not isinstance(raw_line, dict):
                    raise ValueError(f"lines[{index}] must be an object")
                voice_id = _text(raw_line.get("voiceId"))
                if not voice_store.is_safe_voice_id(voice_id):
                    raise ValueError(f"lines[{index}].voiceId is invalid")
                text = _text(raw_line.get("text"))
                if not text:
                    raise ValueError(f"lines[{index}].text is required")
                lines.append(
                    {
                        "voiceId": voice_id,
                        "text": text,
                        "instruction": _text(raw_line.get("instruction")),
                        "cfgScale": _require_cfg(
                            raw_line.get("cfgScale"),
                            field=f"lines[{index}].cfgScale",
                        ),
                        "seed": _optional_seed(raw_line.get("seed")),
                        "pauseAfterMs": _optional_pause_ms(
                            raw_line.get("pauseAfterMs")
                        ),
                    }
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        gate = getattr(state, "gate", None)

        async def _synthesize_lines() -> list[tuple[bytes, int, int]]:
            results: list[tuple[bytes, int, int]] = []
            for line in lines:
                pcm = await provider.synthesize_pcm(
                    text=line["text"],
                    voice_id=line["voiceId"],
                    instruction=line["instruction"],
                    cfg_scale=line["cfgScale"],
                    seed=line["seed"],
                )
                raw_pcm, rate = strip_wav_header_if_needed(pcm, SAMPLE_RATE)
                if not raw_pcm:
                    raise ValueError("Synthesis returned empty audio")
                results.append((raw_pcm, rate, int(line["pauseAfterMs"])))
            return results

        try:
            if gate is not None:
                async with gate.hold():
                    synthesized = await _synthesize_lines()
            else:
                synthesized = await _synthesize_lines()
        except Exception as exc:  # noqa: BLE001 - upstream failure
            raise HTTPException(
                status_code=502, detail=f"Dialogue synthesis failed: {exc}"
            ) from exc

        line_timings: list[dict[str, int]] = []
        cursor_ms = 0
        for index, (raw_pcm, rate, pause_ms) in enumerate(synthesized):
            duration_ms = pcm_duration_ms(raw_pcm, rate)
            line_timings.append(
                {
                    "index": index,
                    "startMs": int(cursor_ms),
                    "durationMs": int(duration_ms),
                    "pauseAfterMs": pause_ms,
                }
            )
            cursor_ms += duration_ms + pause_ms

        combined = concatenate_pcm_with_pauses(
            [(raw_pcm, pause_ms) for raw_pcm, _rate, pause_ms in synthesized],
            SAMPLE_RATE,
        )
        total_duration_ms = pcm_duration_ms(combined, SAMPLE_RATE)
        try:
            encoded, mime_type = await asyncio.to_thread(
                encode_pcm_to_format,
                combined,
                fmt=fmt,
                sample_rate=SAMPLE_RATE,
                ffmpeg_bin=config.ffmpeg_bin,
            )
        except Exception as exc:  # noqa: BLE001 - encoding failure
            raise HTTPException(
                status_code=500, detail=f"Dialogue encoding failed: {exc}"
            ) from exc

        return {
            "audioBase64": base64.b64encode(encoded).decode("ascii"),
            "mimeType": mime_type,
            "totalDurationMs": int(total_duration_ms),
            "lineTimings": line_timings,
        }

    return router


__all__ = ["create_desktop_router"]
