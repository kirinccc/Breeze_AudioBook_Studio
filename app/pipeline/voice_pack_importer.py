"""Shared batch importer for standard Breeze voice packs.

A voice pack is either a directory or a ``.zip`` archive that contains a
``pack_manifest.json`` plus the referenced reference audio / breeze / sample
files.  The importer deliberately has no desktop HTTP-auth dependency so the
same core can be used by the desktop API and by the standalone CLI.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..store.voice_store import VoiceStore
from . import audio_post
from .quality_gate import count_effective_chars

logger = logging.getLogger(__name__)

MANIFEST_FILENAME = "pack_manifest.json"
DEFAULT_SAMPLE_TEXT = "春风拂过山林，远处传来阵阵清脆的鸟鸣声。"

_GENDERS = {"M", "F", "U"}
_AGES = {"child", "youth", "adult", "middle", "elder"}
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_TRUE_VALUES = {"1", "true", "yes", "y", "是"}


class VoicePackImportError(ValueError):
    """Raised when a pack itself cannot be read or safely extracted."""


# -- thin call-time wrappers around audio_post -------------------------------
# Keeping the calls indirect means callers/tests can patch either this module
# or ``app.pipeline.audio_post`` and the replacement is honoured.
def transcode_and_trim_to_wav(*args: Any, **kwargs: Any) -> Any:
    return audio_post.transcode_and_trim_to_wav(*args, **kwargs)


def inspect_reference_audio(*args: Any, **kwargs: Any) -> Any:
    return audio_post.inspect_reference_audio(*args, **kwargs)


def postprocess_pcm_to_opus(*args: Any, **kwargs: Any) -> Any:
    return audio_post.postprocess_pcm_to_opus(*args, **kwargs)


def decode_audio_to_pcm(*args: Any, **kwargs: Any) -> Any:
    return audio_post.decode_audio_to_pcm(*args, **kwargs)


def ogg_opus_duration_ms(*args: Any, **kwargs: Any) -> Any:
    return audio_post.ogg_opus_duration_ms(*args, **kwargs)


def pcm_duration_ms(*args: Any, **kwargs: Any) -> Any:
    return audio_post.pcm_duration_ms(*args, **kwargs)


def strip_wav_header_if_needed(*args: Any, **kwargs: Any) -> Any:
    return audio_post.strip_wav_header_if_needed(*args, **kwargs)


# -- small helpers -----------------------------------------------------------
def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in _TRUE_VALUES


def _as_tags(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw = value
    elif isinstance(value, str) and value.strip():
        raw = [value]
    else:
        return []
    tags: list[str] = []
    for item in raw:
        tag = _text(item)
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def _is_absolute_reference(value: str) -> bool:
    normalized = value.replace("\\", "/")
    return normalized.startswith("/") or bool(_DRIVE_RE.match(normalized))


def _has_parent_segment(value: str) -> bool:
    return any(part == ".." for part in re.split(r"[\\/]+", value))


def _resolve_pack_reference(pack_root: Path, raw_value: Any, label: str) -> Path:
    """Resolve a manifest-relative file, rejecting escapes from ``pack_root``."""
    value = _text(raw_value)
    if not value:
        raise VoicePackImportError(f"{label} is required")
    if _is_absolute_reference(value) or _has_parent_segment(value):
        raise VoicePackImportError(f"unsafe {label} path: {value!r}")
    root = pack_root.resolve()
    target = (root / value).resolve()
    if not target.is_relative_to(root):
        raise VoicePackImportError(f"{label} escapes the pack directory: {value!r}")
    return target


def _require_non_empty_file(path: Path, label: str) -> None:
    if not path.is_file():
        raise VoicePackImportError(f"{label} not found: {path.name}")
    if path.stat().st_size <= 0:
        raise VoicePackImportError(f"{label} is empty: {path.name}")


def _validate_zip_member(info: zipfile.ZipInfo) -> None:
    name = info.filename
    normalized = name.replace("\\", "/")
    if not normalized or "\x00" in normalized:
        raise VoicePackImportError(f"invalid zip entry: {name!r}")
    if normalized.startswith("/") or _DRIVE_RE.match(normalized):
        raise VoicePackImportError(f"absolute zip entry rejected: {name!r}")
    if _has_parent_segment(normalized):
        raise VoicePackImportError(f"parent traversal zip entry rejected: {name!r}")
    mode = info.external_attr >> 16
    if stat.S_ISLNK(mode):
        raise VoicePackImportError(f"symlink zip entry rejected: {name!r}")


def _extract_zip(zip_path: Path, extract_root: Path) -> None:
    try:
        with zipfile.ZipFile(zip_path) as archive:
            infos = archive.infolist()
            for info in infos:
                _validate_zip_member(info)
            archive.extractall(extract_root)
            resolved_root = extract_root.resolve()
            for info in infos:
                target = (extract_root / info.filename).resolve()
                if not target.is_relative_to(resolved_root):
                    raise VoicePackImportError(
                        f"zip entry escapes extraction directory: {info.filename!r}"
                    )
    except VoicePackImportError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise VoicePackImportError(f"unable to read zip pack: {exc}") from exc


def _locate_pack_root(root: Path) -> Path:
    manifest = root / MANIFEST_FILENAME
    if manifest.is_file():
        return root
    candidates = [
        child
        for child in root.iterdir()
        if child.is_dir() and (child / MANIFEST_FILENAME).is_file()
    ]
    if len(candidates) == 1:
        return candidates[0]
    raise VoicePackImportError(f"{MANIFEST_FILENAME} not found in pack root")


def _prepare_pack_root(pack_path: Path, extract_root: Path) -> Path:
    path = pack_path.expanduser()
    if path.is_dir():
        return _locate_pack_root(path.resolve())
    if path.is_file() and path.suffix.lower() == ".zip":
        _extract_zip(path, extract_root)
        return _locate_pack_root(extract_root)
    raise VoicePackImportError(f"voice pack path is not a directory or .zip: {path}")


def _load_manifest(pack_root: Path) -> tuple[str, list[Any]]:
    manifest_path = pack_root / MANIFEST_FILENAME
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise VoicePackImportError(
            f"unable to read {MANIFEST_FILENAME}: {exc}"
        ) from exc

    if isinstance(payload, list):
        return pack_root.name, payload
    if not isinstance(payload, dict):
        raise VoicePackImportError(f"{MANIFEST_FILENAME} must be an object or list")

    pack_name = _text(
        payload.get("pack_name") or payload.get("packName") or payload.get("name")
    ) or pack_root.name
    entries: Any = None
    for key in ("voices", "entries", "items"):
        if key in payload:
            entries = payload[key]
            break
    if entries is None:
        raise VoicePackImportError(f"{MANIFEST_FILENAME} has no voices list")
    if not isinstance(entries, list):
        raise VoicePackImportError(f"{MANIFEST_FILENAME} voices must be a list")
    return pack_name, entries


def _atomic_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent)
    )
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as src:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp_name, destination)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _wav_duration_sec(wav_bytes: bytes) -> float | None:
    import io
    import wave

    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
            frames = reader.getnframes()
            rate = reader.getframerate()
            channels = reader.getnchannels()
    except (wave.Error, EOFError):
        return None
    if frames <= 0 or rate <= 0 or channels <= 0:
        return None
    return frames / (rate * channels)


def _measure_sample_duration_ms(sample_bytes: bytes, ffmpeg_bin: str) -> int:
    parsed = ogg_opus_duration_ms(sample_bytes)
    if isinstance(parsed, int) and parsed > 0:
        return parsed
    pcm = decode_audio_to_pcm(sample_bytes, ffmpeg_bin=ffmpeg_bin)
    duration = pcm_duration_ms(pcm)
    if not isinstance(duration, int) or duration <= 0:
        raise VoicePackImportError("unable to measure sample duration")
    return duration


def _base_cps(sample_text: str, duration_ms: int) -> float:
    if duration_ms <= 0:
        raise VoicePackImportError("sample duration must be positive")
    effective_chars = count_effective_chars(sample_text)[0]
    return round(effective_chars / (duration_ms / 1000.0), 2)


def _entry_error(voice_id: str, exc: Exception) -> dict[str, str]:
    message = _text(exc) or exc.__class__.__name__
    return {"voice_id": voice_id, "error": message}


async def import_voice_pack(
    pack_path: str | Path,
    *,
    voice_store: VoiceStore,
    provider: Any | None = None,
    dry_run: bool = False,
    force: bool = False,
    ffmpeg_bin: str = "",
    default_sample_text: str = DEFAULT_SAMPLE_TEXT,
    on_progress: Callable[[int, int, str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Import every valid voice entry from a directory or ``.zip`` pack."""
    result: dict[str, Any] = {
        "pack_name": "",
        "total": 0,
        "imported": 0,
        "skipped": 0,
        "failed": 0,
        "cancelled": False,
        "warnings": [],
        "errors": [],
        "voice_ids": [],
    }
    warnings: list[str] = result["warnings"]
    errors: list[dict[str, str]] = result["errors"]

    with tempfile.TemporaryDirectory(prefix="breeze_voice_pack_") as temp_dir:
        pack_root = _prepare_pack_root(Path(pack_path), Path(temp_dir))
        pack_name, entries = _load_manifest(pack_root)
        result["pack_name"] = pack_name
        result["total"] = len(entries)

        for index, entry in enumerate(entries, 1):
            if is_cancelled is not None and is_cancelled():
                result["cancelled"] = True
                break

            raw_id = entry.get("voice_id") if isinstance(entry, dict) else ""
            voice_id = _text(raw_id)
            if on_progress is not None:
                on_progress(index, len(entries), voice_id)

            try:
                if not isinstance(entry, dict):
                    raise VoicePackImportError("voice entry must be an object")

                if not voice_store.is_safe_voice_id(voice_id):
                    raise VoicePackImportError(
                        f"invalid voice_id: {voice_id!r}"
                    )

                gender = _text(entry.get("gender")).upper()
                if gender not in _GENDERS:
                    raise VoicePackImportError(
                        f"invalid gender: {_text(entry.get('gender'))!r}"
                    )
                age = _text(entry.get("age")).lower()
                if age not in _AGES:
                    raise VoicePackImportError(
                        f"invalid age: {_text(entry.get('age'))!r}"
                    )

                if not force and voice_store.get_voice(voice_id) is not None:
                    result["skipped"] += 1
                    continue

                timbre_tags = _as_tags(entry.get("timbre_tags"))
                persona_tags = _as_tags(entry.get("persona_tags"))
                genres = _as_tags(entry.get("genres"))
                if not (timbre_tags or persona_tags or genres):
                    warnings.append(
                        f"{voice_id}: no timbre_tags/persona_tags/genres provided"
                    )

                name = _text(entry.get("name")) or voice_id
                description = _text(entry.get("description"))
                language = _text(entry.get("language")) or "zh"
                is_narrator = _as_bool(entry.get("is_narrator"))
                category = _text(entry.get("category")) or (
                    "narrator" if is_narrator else "character"
                )
                ref_text = _text(entry.get("ref_text"))
                sample_text = (
                    _text(entry.get("sample_text"))
                    or ref_text
                    or default_sample_text
                )
                metadata = {
                    "voice_id": voice_id,
                    "voice_type": "personal",
                    "pack_name": pack_name,
                    "source": "pack",
                    "gender": gender,
                    "age": age,
                    "language": language,
                    "category": category,
                    "is_narrator": "true" if is_narrator else "false",
                }

                breeze_value = _text(entry.get("breeze_file"))
                if breeze_value:
                    breeze_path = _resolve_pack_reference(
                        pack_root, breeze_value, "breeze_file"
                    )
                    _require_non_empty_file(breeze_path, "breeze_file")
                    logger.warning(
                        "%s: breeze_file must match the running breeze-server version",
                        voice_id,
                    )
                    warnings.append(
                        f"{voice_id}: breeze_file requires a matching "
                        "breeze-server version"
                    )
                    if not dry_run:
                        _atomic_copy(
                            breeze_path,
                            voice_store.voices_dir / f"{voice_id}.breeze",
                        )
                else:
                    ref_value = _text(entry.get("ref_audio"))
                    if not ref_value:
                        raise VoicePackImportError(
                            "breeze_file or ref_audio is required"
                        )
                    if not ref_text:
                        raise VoicePackImportError("ref_text is required")
                    ref_path = _resolve_pack_reference(
                        pack_root, ref_value, "ref_audio"
                    )
                    _require_non_empty_file(ref_path, "ref_audio")
                    raw_audio = ref_path.read_bytes()
                    transcoded = transcode_and_trim_to_wav(
                        raw_audio, ffmpeg_bin=ffmpeg_bin
                    )
                    if isinstance(transcoded, tuple):
                        wav_bytes = transcoded[0]
                        trimmed_sec = (
                            float(transcoded[2])
                            if len(transcoded) > 2
                            and isinstance(transcoded[2], (int, float))
                            else None
                        )
                    else:
                        wav_bytes = transcoded
                        trimmed_sec = None

                    report = inspect_reference_audio(wav_bytes)
                    duration_sec = None
                    for key in ("duration_sec", "durationSec", "duration"):
                        value = report.get(key) if isinstance(report, dict) else None
                        if isinstance(value, (int, float)):
                            duration_sec = float(value)
                            break
                    if duration_sec is None:
                        duration_sec = _wav_duration_sec(wav_bytes)
                    if duration_sec is None:
                        duration_sec = trimmed_sec
                    if duration_sec is None or not (4.0 <= duration_sec <= 15.0):
                        raise VoicePackImportError(
                            "reference audio duration must be between "
                            f"4.0 and 15.0 seconds (got {duration_sec})"
                        )
                    silence_ratio = None
                    for key in ("silenceRatio", "silence_ratio"):
                        value = report.get(key) if isinstance(report, dict) else None
                        if isinstance(value, (int, float)):
                            silence_ratio = float(value)
                            break
                    if silence_ratio is not None and silence_ratio >= 0.55:
                        raise VoicePackImportError(
                            "reference audio silence ratio is too high "
                            f"({silence_ratio:.2f})"
                        )
                    if isinstance(report, dict) and (
                        report.get("bad") or report.get("verdict") == "bad"
                    ):
                        raise VoicePackImportError(
                            "reference audio failed the quality check"
                        )
                    if not dry_run:
                        if provider is None:
                            raise VoicePackImportError(
                                "provider is required to register ref_audio voices"
                            )
                        await provider.register_voice(
                            name=voice_id,
                            ref_audio_wav=wav_bytes,
                            ref_text=ref_text,
                            description=description,
                            metadata=metadata,
                        )

                base_cps: float | None = None
                sample_value = _text(entry.get("sample_file"))
                if sample_value:
                    sample_path = _resolve_pack_reference(
                        pack_root, sample_value, "sample_file"
                    )
                    _require_non_empty_file(sample_path, "sample_file")
                    sample_bytes = sample_path.read_bytes()
                    duration_ms = _measure_sample_duration_ms(
                        sample_bytes, ffmpeg_bin
                    )
                    base_cps = _base_cps(sample_text, duration_ms)
                    if not dry_run:
                        voice_store.write_sample_opus(voice_id, sample_bytes)
                elif not dry_run and provider is not None:
                    raw_pcm = await provider.synthesize_pcm(
                        text=sample_text,
                        voice_id=voice_id,
                        instruction="",
                        seed=42,
                    )
                    pcm, rate = strip_wav_header_if_needed(
                        raw_pcm, audio_post.SAMPLE_RATE
                    )
                    duration_ms = pcm_duration_ms(pcm, rate)
                    base_cps = _base_cps(sample_text, duration_ms)
                    opus_bytes = postprocess_pcm_to_opus(
                        pcm, sample_rate=rate, ffmpeg_bin=ffmpeg_bin
                    )
                    voice_store.write_sample_opus(voice_id, opus_bytes)

                if not dry_run:
                    voice_store.save_voice_metadata(
                        voice_id,
                        name,
                        description=description,
                        voice_type="personal",
                        tags=_as_tags(entry.get("tags")) or None,
                        is_narrator=is_narrator,
                        gender=gender,
                        age=age,
                        category=category,
                        language=language,
                        sample_text=sample_text,
                        source="pack",
                        timbre_tags=timbre_tags,
                        persona_tags=persona_tags,
                        genres=genres,
                        base_cps=base_cps,
                        pack_name=pack_name,
                    )

                result["imported"] += 1
                result["voice_ids"].append(voice_id)
            except Exception as exc:  # noqa: BLE001 - keep importing the pack
                errors.append(_entry_error(voice_id, exc))
                result["failed"] += 1

    return result


__all__ = ["DEFAULT_SAMPLE_TEXT", "MANIFEST_FILENAME", "VoicePackImportError", "import_voice_pack"]
