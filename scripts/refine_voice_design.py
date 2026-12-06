#!/usr/bin/env python3
"""Refine Breeze TTS 2 voice-design personas with multi-seed blind review.

This is the Batch 4 "track two" factory.  It reads
``scripts/voice_factory_presets/design_personas.json`` and runs two stages:

* ``--generate`` synthesizes ``N`` different seeds per persona at the official
  ``cfg_scale = 4.0``, keeps a small pure-Python acoustic screening pass
  (duration / CPS / silence / clipping / RMS), and writes a self-contained
  local blind-review page (``review.html``) whose progress is persisted in
  ``localStorage`` and can be exported as ``selected_seeds.json``.
* ``--bake-selected selected_seeds.json`` re-synthesizes only the human-picked
  seeds, registers them with the local ``breeze-server`` and writes the same
  standard intermediate layout as the neural-seed track::

      <output_dir>/breeze/<voice_id>.breeze
      <output_dir>/samples/<voice_id>.opus
      <output_dir>/meta.json

Only the Python standard library is used for the acoustic metrics; FFmpeg is
needed only when baking the 48 kHz Opus samples.  ``httpx`` is imported lazily
so the pure helper functions stay importable without the network stack.

Typical usage::

    python scripts/refine_voice_design.py --generate
    python scripts/refine_voice_design.py --generate --only reg_m_adult_cold_sword_001
    python scripts/refine_voice_design.py --bake-selected selected_seeds.json
"""

from __future__ import annotations

import argparse
import array
import asyncio
import hashlib
import io
import json
import math
import os
import re
import struct
import sys
import tempfile
import time
import unicodedata
import wave
from pathlib import Path
from typing import Any, Sequence

# Running ``python scripts/refine_voice_design.py`` puts ``scripts/`` on
# sys.path; make the repository root importable as well.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

PERSONAS_FILENAME = "design_personas.json"
SKELETONS_FILENAME = "neural_skeletons.json"
DEFAULT_PERSONAS_PATH = (
    _REPO_ROOT / "scripts" / "voice_factory_presets" / PERSONAS_FILENAME
)
DEFAULT_OUTPUT_DIR = _REPO_ROOT / "data" / "voice_factory" / "design_curated"
DEFAULT_SERVER_URL = "http://127.0.0.1:8080"

# Breeze TTS 2 official voice-design recommendation.  The value is deliberately
# a constant: the blind-review corpus must stay comparable across personas.
DESIGN_CFG_SCALE = 4.0
DEFAULT_SEEDS = 5
MAX_SELECTABLE_SEEDS = 6

# Acoustic screening gate (see docs/BREEZE_VOICE_LIBRARY_SPEC.md 4.2.2).
MIN_CPS = 2.8
MAX_CPS = 6.2
MAX_SILENCE_RATIO = 0.45
MIN_DURATION_SEC = 4.0
MAX_DURATION_SEC = 12.0
MAX_PEAK_CLIPPING = 0.001

FRAME_SEC = 0.02
SILENCE_FLOOR_DB = -50.0
SILENCE_RELATIVE_DB = 30.0

SAMPLE_TEXT_MIN_CHARS = 30
SAMPLE_TEXT_MAX_CHARS = 40

SAFE_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_GENDERS = {"M", "F", "U"}
_AGES = {"child", "youth", "adult", "middle", "elder"}
_CATEGORIES = {"narrator", "character"}
_ORIGIN_TYPE = "design_curated"
_REVIEW_STORAGE_KEY = "breeze_refine_voice_design_v1"
_INSTALL_HINT = "pip install -e ."

_REQUIRED_FIELDS = (
    "voice_id",
    "name",
    "description",
    "gender",
    "age",
    "category",
    "language",
    "pack_name",
    "origin_type",
    "sample_text",
)
_REQUIRED_LIST_FIELDS = (
    "timbre_tags",
    "persona_tags",
    "genres",
    "pack_ids",
)


class RefineError(RuntimeError):
    """Base error for a clean, actionable CLI failure."""


class PersonaError(RefineError):
    """The persona matrix is missing or invalid."""


class SynthesisError(RefineError):
    """breeze-server returned no usable audio."""


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
def effective_char_count(text: str) -> int:
    """Count speakable characters, ignoring whitespace and punctuation."""
    total = 0
    for char in str(text or ""):
        if char.isspace():
            continue
        if unicodedata.category(char).startswith("P"):
            continue
        total += 1
    return total


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _as_text_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw = value
    elif isinstance(value, str) and value.strip():
        raw = [value]
    else:
        return []
    result: list[str] = []
    for item in raw:
        tag = _text(item)
        if tag and tag not in result:
            result.append(tag)
    return result


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _db(value: float) -> float:
    return 20.0 * math.log10(value) if value > 0 else -120.0


def _wav_frames_to_mono_s16(frames: bytes, channels: int, width: int) -> bytes:
    """Convert interleaved WAV frames to mono signed 16-bit little endian."""
    channels = max(1, int(channels))
    frames = frames[: len(frames) - (len(frames) % max(1, channels * width))]
    if width == 2:
        samples = array.array("h")
        samples.frombytes(frames)
        if sys.byteorder != "little":
            samples.byteswap()
        values = samples
    elif width == 1:
        values = array.array("h", ((byte - 128) * 256 for byte in frames))
    elif width == 4:
        values = array.array(
            "h", (int(value / 65536) for (value,) in struct.iter_unpack("<i", frames))
        )
    else:  # pragma: no cover - breeze-server always emits 16-bit PCM
        raise ValueError(f"不支持的 WAV 采样位宽: {width * 8} bit")

    if channels == 1:
        return values.tobytes()
    mono = array.array("h", bytes(2 * (len(values) // channels)))
    last = len(values) - (len(values) % channels)
    for index in range(0, last, channels):
        total = 0
        for offset in range(channels):
            total += values[index + offset]
        mono[index // channels] = int(total / channels)
    return mono.tobytes()


def pcm_from_audio(
    raw: bytes,
    default_sample_rate: int = 24000,
    ffmpeg_bin: str = "",
) -> tuple[bytes, int]:
    """Return ``(mono_s16le_pcm, sample_rate)`` for WAV/PCM/FFmpeg input."""
    data = bytes(raw or b"")
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(data), "rb") as reader:
                channels = reader.getnchannels()
                width = reader.getsampwidth()
                rate = reader.getframerate()
                frames = reader.readframes(reader.getnframes())
        except (wave.Error, EOFError) as exc:
            raise SynthesisError(f"无法解析 WAV 音频: {exc}") from exc
        return (
            _wav_frames_to_mono_s16(frames, channels, width),
            rate or default_sample_rate,
        )

    compressed = (
        data[:4] == b"OggS"
        or data[:3] == b"ID3"
        or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa")
    )
    if compressed:
        from app.pipeline import audio_post  # noqa: PLC0415 - optional FFmpeg path

        return (
            audio_post.decode_audio_to_pcm(data, default_sample_rate, ffmpeg_bin),
            default_sample_rate,
        )

    return data[: len(data) - (len(data) % 2)], default_sample_rate


def _pcm_to_wav(pcm: bytes, sample_rate: int = 24000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(int(sample_rate))
        writer.writeframes(pcm)
    return buffer.getvalue()


def analyze_pcm_metrics(
    pcm_bytes: bytes, text: str, sample_rate: int = 24000
) -> dict[str, Any]:
    """Compute the pure-Python acoustic metrics used by the first screening.

    ``pcm_bytes`` may be raw mono signed 16-bit little-endian PCM (the
    breeze-server default) or a WAV container.  The result always contains
    ``duration_sec``, ``cps``, ``silence_ratio``, ``peak_clipping`` and
    ``rms_db``; extra diagnostic fields are included for the review page.
    """
    empty = {
        "duration_sec": 0.0,
        "cps": 0.0,
        "silence_ratio": 1.0,
        "peak_clipping": 0.0,
        "rms_db": -120.0,
        "peak_dbfs": -120.0,
        "clipped_samples": 0,
        "max_clip_run": 0,
        "frame_count": 0,
        "sample_count": 0,
        "sample_rate": int(sample_rate),
        "valid": False,
    }
    data = bytes(pcm_bytes or b"")
    if not data:
        return empty

    try:
        pcm, rate = pcm_from_audio(data, sample_rate)
    except Exception:  # noqa: BLE001 - malformed bytes are simply invalid input
        return empty
    rate = max(1, int(rate or sample_rate))
    if len(pcm) < 2:
        return empty

    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if sys.byteorder != "little":
        samples.byteswap()
    total = len(samples)
    if total == 0:
        return empty

    duration = total / float(rate)
    chars = effective_char_count(text)
    cps = chars / duration if duration > 0 else 0.0

    sum_squares = 0
    peak_abs = 0
    clipped_samples = 0
    max_clip_run = 0
    current_run = 0
    for sample in samples:
        magnitude = abs(int(sample))
        if magnitude > peak_abs:
            peak_abs = magnitude
        sum_squares += magnitude * magnitude
        if magnitude >= 32760:
            clipped_samples += 1
            current_run += 1
            if current_run > max_clip_run:
                max_clip_run = current_run
        else:
            current_run = 0

    rms = math.sqrt(sum_squares / float(total))
    rms_db = _db(rms / 32768.0)
    peak_dbfs = _db(peak_abs / 32768.0)
    silence_threshold = max(SILENCE_FLOOR_DB, rms_db - SILENCE_RELATIVE_DB)

    frame_size = max(1, int(round(rate * FRAME_SEC)))
    silent_frames = 0
    frame_count = 0
    for start in range(0, total, frame_size):
        chunk = samples[start : start + frame_size]
        if not chunk:
            continue
        frame_count += 1
        energy = 0
        for sample in chunk:
            energy += int(sample) * int(sample)
        frame_rms = math.sqrt(energy / float(len(chunk)))
        if frame_rms <= 0 or _db(frame_rms / 32768.0) < silence_threshold:
            silent_frames += 1

    return {
        "duration_sec": round(duration, 3),
        "cps": round(cps, 2),
        "silence_ratio": round(
            silent_frames / frame_count if frame_count else 1.0, 3
        ),
        "peak_clipping": round(clipped_samples / float(total), 5),
        "rms_db": round(rms_db, 2),
        "peak_dbfs": round(peak_dbfs, 2),
        "clipped_samples": clipped_samples,
        "max_clip_run": max_clip_run,
        "frame_count": frame_count,
        "sample_count": total,
        "sample_rate": rate,
        "valid": True,
    }


def _quality_score(metrics: dict[str, Any]) -> float:
    """Score a kept candidate: 100 is ideal, lower is less natural."""
    cps = float(metrics.get("cps") or 0.0)
    silence = float(metrics.get("silence_ratio") or 0.0)
    clipping = float(metrics.get("peak_clipping") or 0.0)
    duration = float(metrics.get("duration_sec") or 0.0)
    rms_db = float(metrics.get("rms_db") if metrics.get("rms_db") is not None else -120.0)

    cps_penalty = min(18.0, abs(cps - 4.3) * 9.0)
    silence_penalty = min(20.0, silence * 55.0)
    clipping_penalty = min(25.0, clipping * 6000.0)
    if 5.0 <= duration <= 9.0:
        duration_penalty = 0.0
    elif duration < 5.0:
        duration_penalty = min(12.0, (5.0 - duration) * 4.0)
    else:
        duration_penalty = min(12.0, (duration - 9.0) * 3.0)
    rms_penalty = min(10.0, abs(rms_db + 18.0) * 0.7)

    score = 100.0 - (
        cps_penalty
        + silence_penalty
        + clipping_penalty
        + duration_penalty
        + rms_penalty
    )
    return round(max(0.0, min(100.0, score)), 2)


def score_and_filter_candidates(
    candidates: Sequence[dict[str, Any]],
    *,
    min_cps: float = MIN_CPS,
    max_cps: float = MAX_CPS,
    max_silence_ratio: float = MAX_SILENCE_RATIO,
    min_duration_sec: float = MIN_DURATION_SEC,
    max_duration_sec: float = MAX_DURATION_SEC,
    max_peak_clipping: float = MAX_PEAK_CLIPPING,
) -> dict[str, Any]:
    """Apply the acoustic gate and rank the survivors by naturalness.

    Every input item is copied.  Kept items gain ``passed=True`` and a
    ``quality_score``; rejected items gain ``passed=False`` and a
    ``reject_reasons`` list explaining each failed rule.
    """
    kept: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for item in candidates or []:
        candidate = dict(item)
        if isinstance(candidate.get("metrics"), dict):
            metrics = candidate["metrics"]
        else:
            metrics = candidate
            candidate["metrics"] = {
                key: value for key, value in metrics.items() if key != "metrics"
            }
        for key in (
            "duration_sec",
            "cps",
            "silence_ratio",
            "peak_clipping",
            "rms_db",
        ):
            if key not in candidate and key in metrics:
                candidate[key] = metrics[key]

        reasons: list[str] = []
        if candidate.get("error"):
            reasons.append(f"合成失败: {_text(candidate.get('error'))}")

        duration = float(metrics.get("duration_sec") or 0.0)
        cps = float(metrics.get("cps") or 0.0)
        silence = float(metrics.get("silence_ratio") or 0.0)
        clipping = float(metrics.get("peak_clipping") or 0.0)
        valid = metrics.get("valid", duration > 0)

        if not valid or duration <= 0:
            reasons.append("音频为空或无法解析")
        else:
            if cps < min_cps or cps > max_cps:
                reasons.append(
                    f"语速异常 cps={cps:.2f}（要求 {min_cps:.1f}-{max_cps:.1f}）"
                )
            if silence > max_silence_ratio:
                reasons.append(
                    f"静音占比过高 {silence:.2f}（上限 {max_silence_ratio:.2f}）"
                )
            if duration < min_duration_sec or duration > max_duration_sec:
                reasons.append(
                    f"时长异常 {duration:.2f}s"
                    f"（要求 {min_duration_sec:.1f}-{max_duration_sec:.1f}s）"
                )
            if clipping > max_peak_clipping:
                reasons.append(
                    f"削波爆音 peak_clipping={clipping:.4f}"
                )

        if reasons:
            candidate["passed"] = False
            candidate["reject_reasons"] = reasons
            candidate["quality_score"] = 0.0
            rejected.append(candidate)
        else:
            candidate["passed"] = True
            candidate["reject_reasons"] = []
            candidate["quality_score"] = _quality_score(metrics)
            kept.append(candidate)

    kept.sort(
        key=lambda item: (
            float(item.get("quality_score") or 0.0),
            float(item.get("metrics", {}).get("duration_sec") or 0.0),
        ),
        reverse=True,
    )
    return {
        "kept": kept,
        "rejected": rejected,
        "total": len(kept) + len(rejected),
    }


# ---------------------------------------------------------------------------
# Persona matrix loading / validation
# ---------------------------------------------------------------------------
def _neural_voice_ids(path: Path | None = None) -> set[str]:
    """Return track-one ids so the curated matrix never collides with them."""
    skeleton_path = (
        Path(path)
        if path is not None
        else DEFAULT_PERSONAS_PATH.with_name(SKELETONS_FILENAME)
    )
    try:
        payload = json.loads(skeleton_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if isinstance(payload, dict):
        payload = payload.get("voices") or payload.get("skeletons")
    if not isinstance(payload, list):
        return set()
    return {
        _text(entry.get("voice_id"))
        for entry in payload
        if isinstance(entry, dict) and _text(entry.get("voice_id"))
    }


def validate_personas(
    entries: Sequence[Any], *, neural_ids: set[str] | None = None
) -> list[str]:
    """Validate the persona matrix; return human-readable problems."""
    problems: list[str] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            problems.append(f"第 {index} 条不是 JSON 对象")
            continue
        voice_id = _text(entry.get("voice_id"))
        prefix = f"第 {index} 条（{voice_id or '?'}）"
        for field in _REQUIRED_FIELDS:
            if not _text(entry.get(field)):
                problems.append(f"{prefix}: 缺少字段 {field}")

        if voice_id:
            if not SAFE_VOICE_ID_RE.fullmatch(voice_id):
                problems.append(f"{prefix}: voice_id 不合法")
            elif not voice_id.startswith("reg_"):
                problems.append(f"{prefix}: voice_id 必须以 reg_ 开头")
            if voice_id in seen:
                problems.append(f"{prefix}: voice_id 重复")
            seen.add(voice_id)
            if neural_ids and voice_id in neural_ids:
                problems.append(f"{prefix}: 与 neural_skeletons.json 冲突")

        if _text(entry.get("gender")).upper() not in _GENDERS:
            problems.append(f"{prefix}: gender 必须是 M/F/U")
        if _text(entry.get("age")).lower() not in _AGES:
            problems.append(f"{prefix}: age 不合法")
        if _text(entry.get("category")).lower() not in _CATEGORIES:
            problems.append(f"{prefix}: category 必须是 narrator/character")
        if _text(entry.get("language")) != "zh":
            problems.append(f"{prefix}: language 必须是 zh")
        if _text(entry.get("origin_type")) != _ORIGIN_TYPE:
            problems.append(f"{prefix}: origin_type 必须是 design_curated")
        if not isinstance(entry.get("is_narrator"), bool):
            problems.append(f"{prefix}: is_narrator 必须是布尔值")

        for field in _REQUIRED_LIST_FIELDS:
            if not _as_text_list(entry.get(field)):
                problems.append(f"{prefix}: {field} 必须是非空列表")
        pack_name = _text(entry.get("pack_name"))
        pack_ids = _as_text_list(entry.get("pack_ids"))
        if pack_name and pack_ids and pack_name not in pack_ids:
            problems.append(f"{prefix}: pack_name 必须包含在 pack_ids 中")

        sample_text = _text(entry.get("sample_text"))
        if sample_text:
            length = len(sample_text)
            effective = effective_char_count(sample_text)
            if not (
                SAMPLE_TEXT_MIN_CHARS <= length <= SAMPLE_TEXT_MAX_CHARS
                and SAMPLE_TEXT_MIN_CHARS <= effective <= SAMPLE_TEXT_MAX_CHARS
            ):
                problems.append(
                    f"{prefix}: sample_text 必须为 "
                    f"{SAMPLE_TEXT_MIN_CHARS}-{SAMPLE_TEXT_MAX_CHARS} 字"
                    f"（当前 {length} 字 / 有效 {effective} 字）"
                )
    return problems


def load_personas(
    path: str | Path | None = None, *, validate: bool = True
) -> list[dict[str, Any]]:
    """Load and normalise the curated persona matrix."""
    persona_path = Path(path) if path is not None else DEFAULT_PERSONAS_PATH
    try:
        payload = json.loads(persona_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PersonaError(f"无法读取人设矩阵 {persona_path}: {exc}") from exc
    except ValueError as exc:
        raise PersonaError(f"人设矩阵不是合法 JSON {persona_path}: {exc}") from exc

    if isinstance(payload, dict):
        payload = payload.get("voices") or payload.get("personas")
    if not isinstance(payload, list) or not all(
        isinstance(item, dict) for item in payload
    ):
        raise PersonaError("人设矩阵必须是对象数组，或包含 voices 数组的对象")

    entries: list[dict[str, Any]] = []
    for item in payload:
        entry = dict(item)
        entry["voice_id"] = _text(entry.get("voice_id"))
        entry["name"] = _text(entry.get("name"))
        entry["description"] = _text(entry.get("description"))
        entry["gender"] = _text(entry.get("gender")).upper()
        entry["age"] = _text(entry.get("age")).lower()
        entry["category"] = _text(entry.get("category")).lower()
        entry["language"] = _text(entry.get("language")) or "zh"
        entry["is_narrator"] = bool(entry.get("is_narrator"))
        entry["pack_name"] = _text(entry.get("pack_name"))
        entry["origin_type"] = _text(entry.get("origin_type")) or _ORIGIN_TYPE
        entry["sample_text"] = _text(entry.get("sample_text"))
        for field in _REQUIRED_LIST_FIELDS:
            entry[field] = _as_text_list(entry.get(field))
        entries.append(entry)

    if validate:
        problems = validate_personas(entries, neural_ids=_neural_voice_ids())
        if problems:
            raise PersonaError("人设矩阵校验失败：\n  - " + "\n  - ".join(problems))
    return entries


def select_personas(
    entries: Sequence[dict[str, Any]], only: str = ""
) -> list[dict[str, Any]]:
    """Filter personas by comma separated id / name / 1-based index."""
    selectors = [item.strip() for item in (only or "").split(",") if item.strip()]
    if not selectors:
        return list(entries)
    by_id = {_text(entry.get("voice_id")): entry for entry in entries}
    by_name = {_text(entry.get("name")): entry for entry in entries}
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    unknown: list[str] = []
    for selector in selectors:
        entry = None
        if selector.isdigit():
            index = int(selector)
            if 1 <= index <= len(entries):
                entry = entries[index - 1]
        else:
            entry = by_id.get(selector) or by_name.get(selector)
        if entry is None:
            unknown.append(selector)
            continue
        voice_id = _text(entry.get("voice_id"))
        if voice_id not in seen:
            seen.add(voice_id)
            selected.append(entry)
    if unknown:
        raise ValueError(f"未知的 --only 选择器: {', '.join(unknown)}")
    return selected


# ---------------------------------------------------------------------------
# Disk helpers
# ---------------------------------------------------------------------------
def _atomic_write_bytes(path: Path, data: bytes) -> None:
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
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"))


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _candidate_dir(output_dir: Path, voice_id: str) -> Path:
    return output_dir / "candidates" / voice_id


def _manifest_path(output_dir: Path, voice_id: str) -> Path:
    return _candidate_dir(output_dir, voice_id) / "manifest.json"


def deterministic_seeds(voice_id: str, count: int = DEFAULT_SEEDS) -> list[int]:
    """Return stable, distinct seeds so a resume reproduces the same takes."""
    count = max(1, int(count))
    digest = hashlib.sha256(voice_id.encode("utf-8")).digest()
    base = 10000 + int.from_bytes(digest[:4], "big") % 90000
    return [base + index * 197 for index in range(count)]


# ---------------------------------------------------------------------------
# Blind-review HTML
# ---------------------------------------------------------------------------
_REVIEW_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Breeze 人设音色盲选</title>
<style>
  :root { --bg:#14161a; --panel:#1d2127; --line:#303741; --text:#e8ebf0;
          --muted:#98a2b3; --accent:#6ea8fe; --good:#3fb950; --bad:#f85149; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
         font:14px/1.6 "Microsoft YaHei",system-ui,sans-serif; }
  header { position:sticky; top:0; z-index:5; display:flex; flex-wrap:wrap;
           gap:12px; align-items:center; padding:12px 18px;
           background:rgba(20,22,26,.96); border-bottom:1px solid var(--line); }
  .progress { font-size:16px; font-weight:600; margin-right:auto; }
  .progress strong { color:var(--accent); }
  .filters { display:flex; gap:6px; }
  button { background:#252b33; color:var(--text); border:1px solid var(--line);
           border-radius:7px; padding:6px 12px; cursor:pointer; font:inherit; }
  button:hover { border-color:var(--accent); }
  button.active { background:var(--accent); color:#0b1220; border-color:var(--accent); }
  button.export { background:var(--good); color:#07130a; border-color:var(--good);
                  font-weight:700; }
  main { max-width:1080px; margin:0 auto; padding:22px 18px 90px; }
  .group-head { display:flex; flex-wrap:wrap; gap:10px; align-items:baseline; }
  .group-head h1 { font-size:22px; margin:0; }
  .pill { color:var(--muted); border:1px solid var(--line); border-radius:999px;
          padding:1px 9px; font-size:12px; }
  .desc { color:#c5ccd6; margin:10px 0 4px; }
  .sample { color:var(--muted); font-style:italic; margin:4px 0 16px; }
  .candidate { display:grid; grid-template-columns:34px 1fr auto; gap:10px;
               align-items:center; background:var(--panel); border:1px solid var(--line);
               border-radius:10px; padding:10px 12px; margin:8px 0; }
  .candidate.selected { border-color:var(--good); box-shadow:0 0 0 1px var(--good) inset; }
  .candidate.rejected { opacity:.5; }
  .num { font-weight:700; color:var(--accent); text-align:center; }
  .seed { font-weight:600; }
  .metrics { color:var(--muted); font-size:12px; }
  .actions { display:flex; gap:6px; }
  .actions button { padding:5px 10px; font-size:12px; }
  .empty { color:var(--muted); padding:40px; text-align:center; }
  footer { position:fixed; bottom:0; left:0; right:0; background:rgba(20,22,26,.96);
           border-top:1px solid var(--line); color:var(--muted);
           padding:8px 18px; font-size:12px; display:flex; gap:16px; flex-wrap:wrap; }
  kbd { background:#252b33; border:1px solid var(--line); border-radius:4px;
        padding:0 5px; color:var(--text); }
  .toast { position:fixed; right:18px; bottom:46px; background:#252b33;
           border:1px solid var(--accent); border-radius:8px; padding:8px 12px;
           opacity:0; transition:opacity .2s; pointer-events:none; }
  .toast.show { opacity:1; }
</style>
</head>
<body>
<header>
  <div class="progress">已完成 <strong id="done-count">0</strong> / <span id="total-count">0</span> 组</div>
  <div class="filters" id="filters">
    <button data-filter="all" class="active">全部</button>
    <button data-filter="unmarked">未标</button>
    <button data-filter="rejected">已淘汰</button>
  </div>
  <button class="export" id="export-btn">导出 selected_seeds.json</button>
</header>
<main id="app"><div class="empty">正在加载候选…</div></main>
<footer>
  <span><kbd>Space</kbd> 播/停</span>
  <span><kbd>1</kbd>-<kbd>6</kbd> 选最佳 Seed</span>
  <span><kbd>X</kbd> 淘汰整组</span>
  <span><kbd>Enter</kbd> / <kbd>→</kbd> 下一组</span>
  <span><kbd>←</kbd> 上一组</span>
  <span>所有选择实时保存到 localStorage</span>
</footer>
<div class="toast" id="toast"></div>
<script id="groups-data" type="application/json">__GROUPS_JSON__</script>
<script>
(function () {
  "use strict";
  const STORAGE_KEY = "__STORAGE_KEY__";
  const groups = JSON.parse(document.getElementById("groups-data").textContent || "[]");
  const app = document.getElementById("app");
  const doneEl = document.getElementById("done-count");
  const totalEl = document.getElementById("total-count");
  const toastEl = document.getElementById("toast");
  const audio = new Audio();
  let currentIndex = 0;
  let filter = "all";
  let playingKey = "";
  let state = loadState();

  function loadState() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      const parsed = raw ? JSON.parse(raw) : {};
      return {
        entries: parsed.entries && typeof parsed.entries === "object" ? parsed.entries : {},
        currentIndex: Number.isInteger(parsed.currentIndex) ? parsed.currentIndex : 0,
        filter: typeof parsed.filter === "string" ? parsed.filter : "all"
      };
    } catch (err) {
      return { entries: {}, currentIndex: 0, filter: "all" };
    }
  }

  function saveState() {
    state.currentIndex = currentIndex;
    state.filter = filter;
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch (err) {
      toast("localStorage 写入失败：" + err);
    }
  }

  function toast(message) {
    toastEl.textContent = message;
    toastEl.classList.add("show");
    clearTimeout(toast._timer);
    toast._timer = setTimeout(function () { toastEl.classList.remove("show"); }, 1600);
  }

  function entryFor(group) {
    return state.entries[group.voice_id] || null;
  }

  function statusFor(group) {
    const entry = entryFor(group);
    if (!entry) return "unmarked";
    if (entry.status === "rejected") return "rejected";
    if (entry.status === "selected") return "selected";
    return "unmarked";
  }

  function visibleIndexes() {
    const result = [];
    groups.forEach(function (group, index) {
      const status = statusFor(group);
      if (filter === "all") result.push(index);
      else if (filter === "unmarked" && status === "unmarked") result.push(index);
      else if (filter === "rejected" && status === "rejected") result.push(index);
    });
    return result;
  }

  function currentGroup() {
    if (!groups.length) return null;
    currentIndex = Math.max(0, Math.min(currentIndex, groups.length - 1));
    return groups[currentIndex];
  }

  function updateProgress() {
    const done = groups.filter(function (group) {
      const status = statusFor(group);
      return status === "selected" || status === "rejected";
    }).length;
    doneEl.textContent = String(done);
    totalEl.textContent = String(groups.length);
  }

  function sortedCandidates(group) {
    return (group.candidates || []).slice().sort(function (a, b) {
      return (Number(b.quality_score) || 0) - (Number(a.quality_score) || 0);
    });
  }

  function candidateAudio(candidate) {
    return candidate.audio_data_uri || candidate.audio || candidate.audio_path || "";
  }

  function audioKey(group, candidate) {
    return group.voice_id + ":" + String(candidate.seed);
  }

  function playCandidate(group, candidate) {
    const src = candidateAudio(candidate);
    if (!src) { toast("该候选没有可播放音频"); return; }
    const key = audioKey(group, candidate);
    if (playingKey === key && !audio.paused) {
      audio.pause();
      playingKey = "";
      markPlaying();
      return;
    }
    audio.pause();
    audio.src = src;
    audio.currentTime = 0;
    playingKey = key;
    audio.play().then(function () {
      markPlaying();
    }).catch(function (err) {
      playingKey = "";
      markPlaying();
      toast("播放失败：" + err);
    });
  }

  function markPlaying() {
    document.querySelectorAll(".candidate").forEach(function (row) {
      const key = row.getAttribute("data-key") || "";
      row.classList.toggle("playing", Boolean(playingKey) && key === playingKey);
      const button = row.querySelector(".play-btn");
      if (button) button.textContent = (Boolean(playingKey) && key === playingKey) ? "⏸ 暂停" : "▶ 试听";
    });
  }

  function selectCandidate(group, candidate) {
    state.entries[group.voice_id] = {
      status: "selected",
      voice_id: group.voice_id,
      name: group.name || "",
      seed: Number(candidate.seed),
      quality_score: Number(candidate.quality_score) || 0,
      candidate_audio: candidateAudio(candidate),
      duration_sec: Number(candidate.duration_sec || candidate.metrics && candidate.metrics.duration_sec) || 0,
      cps: Number(candidate.cps || candidate.metrics && candidate.metrics.cps) || 0,
      silence_ratio: Number(candidate.silence_ratio || candidate.metrics && candidate.metrics.silence_ratio) || 0,
      updated_at: new Date().toISOString()
    };
    saveState();
    updateProgress();
    render();
    toast("已选择 Seed " + candidate.seed);
  }

  function toggleReject(group) {
    const entry = entryFor(group);
    if (entry && entry.status === "rejected") {
      delete state.entries[group.voice_id];
      saveState();
      render();
      toast("已取消淘汰");
      return;
    }
    state.entries[group.voice_id] = {
      status: "rejected",
      voice_id: group.voice_id,
      name: group.name || "",
      updated_at: new Date().toISOString()
    };
    saveState();
    updateProgress();
    render();
    toast("已淘汰整组");
  }

  function nextGroup() {
    const visible = visibleIndexes();
    if (!visible.length) return;
    const position = visible.indexOf(currentIndex);
    if (position >= 0 && position < visible.length - 1) {
      currentIndex = visible[position + 1];
    } else if (position < 0) {
      currentIndex = visible[0];
    } else {
      toast("已经是最后一组");
      return;
    }
    saveState();
    render();
  }

  function prevGroup() {
    const visible = visibleIndexes();
    if (!visible.length) return;
    const position = visible.indexOf(currentIndex);
    if (position > 0) {
      currentIndex = visible[position - 1];
    } else if (position < 0) {
      currentIndex = visible[visible.length - 1];
    } else {
      toast("已经是第一组");
      return;
    }
    saveState();
    render();
  }

  function metricsText(candidate) {
    const m = candidate.metrics || candidate;
    const duration = Number(candidate.duration_sec || m.duration_sec || 0);
    const cps = Number(candidate.cps || m.cps || 0);
    const silence = Number(candidate.silence_ratio || m.silence_ratio || 0);
    const clipping = Number(candidate.peak_clipping || m.peak_clipping || 0);
    const score = Number(candidate.quality_score || 0);
    return "时长 " + duration.toFixed(2) + "s · cps " + cps.toFixed(2) +
      " · 静音比 " + (silence * 100).toFixed(1) + "%" +
      " · 削波 " + (clipping * 100).toFixed(2) + "%" +
      " · 初筛分 " + score.toFixed(1);
  }

  function render() {
    updateProgress();
    const visible = visibleIndexes();
    if (!groups.length) {
      app.innerHTML = '<div class="empty">尚未生成候选，请先运行 --generate。</div>';
      return;
    }
    if (!visible.length) {
      app.innerHTML = '<div class="empty">当前筛选下没有分组。</div>';
      return;
    }
    if (visible.indexOf(currentIndex) < 0) currentIndex = visible[0];
    const group = groups[currentIndex];
    if (!group) return;
    const entry = entryFor(group);
    const candidates = sortedCandidates(group);
    const head = document.createElement("section");
    const tags = [].concat(group.timbre_tags || [], group.persona_tags || [], group.genres || []);
    const tagHtml = tags.map(function (tag) {
      return '<span class="pill">' + escapeHtml(tag) + "</span>";
    }).join(" ");
    head.innerHTML =
      '<div class="group-head"><h1>' + escapeHtml(group.name || group.voice_id) +
      '</h1><span class="pill">' + escapeHtml(group.voice_id) + "</span>" +
      '<span class="pill">' + escapeHtml(group.gender || "") + " / " +
      escapeHtml(group.age || "") + " / " + escapeHtml(group.pack_name || "") +
      "</span>" + tagHtml + "</div>" +
      '<p class="desc">' + escapeHtml(group.description || "") + "</p>" +
      '<p class="sample">试听范文：' + escapeHtml(group.sample_text || "") + "</p>" +
      (entry ? '<p class="sample">当前状态：' + escapeHtml(entry.status) +
        (entry.seed ? " · Seed " + escapeHtml(String(entry.seed)) : "") + "</p>" : "");

    const list = document.createElement("div");
    if (!candidates.length) {
      list.innerHTML = '<div class="empty">本组没有通过声学初筛的候选，可按 X 淘汰整组。</div>';
    }
    candidates.slice(0, MAX_SELECTABLE_SEEDS_PLACEHOLDER).forEach(function (candidate, index) {
      const row = document.createElement("div");
      const failed = candidate.passed === false;
      row.className = "candidate" + (entry && Number(entry.seed) === Number(candidate.seed) && entry.status === "selected" ? " selected" : "") + (failed ? " rejected" : "");
      row.setAttribute("data-key", audioKey(group, candidate));
      row.innerHTML =
        '<div class="num">' + (index + 1) + "</div>" +
        '<div><div class="seed">Seed ' + escapeHtml(String(candidate.seed)) + "</div>" +
        '<div class="metrics">' + escapeHtml(metricsText(candidate)) +
        (failed ? ' · <span style="color:var(--bad)">未过初筛</span>' : "") + "</div></div>" +
        '<div class="actions"><button class="play-btn">▶ 试听</button>' +
        '<button class="pick-btn"' + (failed ? " disabled" : "") + ">选为最佳</button></div>";
      row.querySelector(".play-btn").addEventListener("click", function () {
        playCandidate(group, candidate);
      });
      row.querySelector(".pick-btn").addEventListener("click", function () {
        if (!failed) selectCandidate(group, candidate);
      });
      list.appendChild(row);
    });

    app.innerHTML = "";
    app.appendChild(head);
    app.appendChild(list);
    markPlaying();
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function exportSelections() {
    const selections = [];
    const rejected = [];
    groups.forEach(function (group) {
      const entry = entryFor(group);
      if (!entry) return;
      if (entry.status === "rejected") {
        rejected.push(group.voice_id);
        return;
      }
      if (entry.status !== "selected") return;
      selections.push({
        voice_id: group.voice_id,
        name: group.name || "",
        seed: entry.seed,
        quality_score: entry.quality_score,
        candidate_audio: entry.candidate_audio,
        duration_sec: entry.duration_sec,
        cps: entry.cps,
        silence_ratio: entry.silence_ratio,
        selected_at: entry.updated_at
      });
    });
    const payload = {
      schema_version: 1,
      generator: "scripts/refine_voice_design.py",
      cfg_scale: 4.0,
      exported_at: new Date().toISOString(),
      total_groups: groups.length,
      selected_count: selections.length,
      rejected_count: rejected.length,
      selections: selections,
      rejected: rejected
    };
    const blob = new Blob([JSON.stringify(payload, null, 2) + "\\n"], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "selected_seeds.json";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    toast("已导出 " + selections.length + " 个选择");
  }

  document.getElementById("filters").addEventListener("click", function (event) {
    const button = event.target.closest("button[data-filter]");
    if (!button) return;
    filter = button.getAttribute("data-filter");
    document.querySelectorAll("#filters button").forEach(function (item) {
      item.classList.toggle("active", item === button);
    });
    saveState();
    render();
  });
  document.getElementById("export-btn").addEventListener("click", exportSelections);

  audio.addEventListener("ended", function () { playingKey = ""; markPlaying(); });
  audio.addEventListener("pause", function () { if (audio.ended) { playingKey = ""; markPlaying(); } });

  document.addEventListener("keydown", function (event) {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    const key = event.key;
    const group = currentGroup();
    if (!group) return;
    if (key === " " || key === "Spacebar") {
      event.preventDefault();
      if (playingKey && !audio.paused) {
        audio.pause();
        playingKey = "";
        markPlaying();
        return;
      }
      const candidates = sortedCandidates(group).filter(function (candidate) { return candidate.passed !== false; });
      if (!candidates.length) { toast("本组没有可试听候选"); return; }
      const entry = entryFor(group);
      let target = candidates[0];
      if (entry && entry.seed) {
        const matched = candidates.find(function (candidate) { return Number(candidate.seed) === Number(entry.seed); });
        if (matched) target = matched;
      }
      playCandidate(group, target);
      return;
    }
    if (/^[1-6]$/.test(key)) {
      const candidates = sortedCandidates(group).filter(function (candidate) { return candidate.passed !== false; });
      const index = Number(key) - 1;
      if (index < candidates.length) {
        event.preventDefault();
        selectCandidate(group, candidates[index]);
      }
      return;
    }
    if (key === "x" || key === "X") {
      event.preventDefault();
      toggleReject(group);
      return;
    }
    if (key === "Enter" || key === "ArrowRight") {
      event.preventDefault();
      nextGroup();
      return;
    }
    if (key === "ArrowLeft") {
      event.preventDefault();
      prevGroup();
    }
  });

  totalEl.textContent = String(groups.length);
  currentIndex = Math.max(0, Math.min(state.currentIndex, Math.max(0, groups.length - 1)));
  filter = state.filter || "all";
  document.querySelectorAll("#filters button").forEach(function (button) {
    button.classList.toggle("active", button.getAttribute("data-filter") === filter);
  });
  render();
})();
</script>
</body>
</html>
"""


def render_review_html(groups: list[dict[str, Any]]) -> str:
    """Render the self-contained single-page blind-review HTML.

    ``groups`` is a list of persona blocks; every block carries ``candidates``
    with the acoustic metrics and an ``audio`` relative path or data URI.  All
    CSS/JS is inline, the selection state lives in ``localStorage`` and the
    export button produces ``selected_seeds.json``.
    """
    clean_groups: list[dict[str, Any]] = []
    for group in groups or []:
        entry = dict(group)
        candidates = []
        for candidate in entry.get("candidates") or []:
            item = dict(candidate)
            metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
            for field in (
                "duration_sec",
                "cps",
                "silence_ratio",
                "peak_clipping",
                "rms_db",
            ):
                if field not in item and field in metrics:
                    item[field] = metrics[field]
            candidates.append(item)
        candidates.sort(
            key=lambda item: float(item.get("quality_score") or 0.0), reverse=True
        )
        entry["candidates"] = candidates
        clean_groups.append(entry)

    payload = json.dumps(clean_groups, ensure_ascii=False).replace("</", "<\\/")
    html = _REVIEW_TEMPLATE.replace("__GROUPS_JSON__", payload)
    html = html.replace("__STORAGE_KEY__", _REVIEW_STORAGE_KEY)
    html = html.replace("MAX_SELECTABLE_SEEDS_PLACEHOLDER", str(MAX_SELECTABLE_SEEDS))
    return html


def write_review_html(output_dir: Path, groups: list[dict[str, Any]]) -> Path:
    path = output_dir / "review.html"
    _atomic_write_bytes(path, render_review_html(groups).encode("utf-8"))
    return path


# ---------------------------------------------------------------------------
# Generation stage A
# ---------------------------------------------------------------------------
def _load_manifest(output_dir: Path, voice_id: str) -> dict[str, Any]:
    payload = _read_json(_manifest_path(output_dir, voice_id), {})
    return payload if isinstance(payload, dict) else {}


async def _post_design_audio(
    client: Any, persona: dict[str, Any], seed: int, *, timeout: float = 600.0
) -> bytes:
    """Call breeze-server voice design and return the raw response bytes."""
    fields = {
        "text": _text(persona.get("sample_text")),
        "instruction": _text(persona.get("description")),
        "cfg_scale": f"{DESIGN_CFG_SCALE:.4f}",
        "seed": str(int(seed)),
    }
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            response = await client.post(
                "/v1/audio/speech",
                files={key: (None, value) for key, value in fields.items()},
                timeout=timeout,
            )
            if response.status_code == 409 and attempt < 3:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            response.raise_for_status()
            if not response.content:
                raise SynthesisError("breeze-server 返回空音频")
            return response.content
        except Exception as exc:  # noqa: BLE001 - surfaced after retries
            last_error = exc
            if attempt < 3:
                await asyncio.sleep(0.6 * (2**attempt))
    raise SynthesisError(
        f"Voice Design 合成失败（seed={seed}）：{last_error}"
    )


async def _generate_one(
    client: Any,
    persona: dict[str, Any],
    *,
    output_dir: Path,
    seed_count: int,
    force: bool,
    ffmpeg_bin: str,
) -> dict[str, Any]:
    voice_id = _text(persona.get("voice_id"))
    candidate_dir = _candidate_dir(output_dir, voice_id)
    candidate_dir.mkdir(parents=True, exist_ok=True)
    seeds = deterministic_seeds(voice_id, seed_count)
    candidates: list[dict[str, Any]] = []

    def build_candidate(seed: int, pcm: bytes, rate: int) -> dict[str, Any]:
        metrics = analyze_pcm_metrics(
            pcm, _text(persona.get("sample_text")), rate
        )
        candidate = {
            "seed": seed,
            "file": f"{voice_id}/{seed}.wav",
            "audio": f"candidates/{voice_id}/{seed}.wav",
            "sample_rate": rate,
            **metrics,
        }
        candidate.pop("valid", None)
        return candidate

    for seed in seeds:
        audio_path = candidate_dir / f"{seed}.wav"
        if not force and audio_path.is_file():
            try:
                pcm, rate = pcm_from_audio(
                    audio_path.read_bytes(), 24000, ffmpeg_bin
                )
            except Exception:  # noqa: BLE001 - regenerated below
                pcm, rate = b"", 24000
            if pcm:
                candidates.append(build_candidate(seed, pcm, rate))
                continue

        print(f"  [{voice_id}] 合成 seed={seed} ...", flush=True)
        try:
            raw = await _post_design_audio(client, persona, seed)
            pcm, rate = pcm_from_audio(raw, 24000, ffmpeg_bin)
            if not pcm:
                raise SynthesisError("解码后 PCM 为空")
        except Exception as exc:  # noqa: BLE001 - one seed must not stop a group
            candidates.append(
                {
                    "seed": seed,
                    "file": "",
                    "error": str(exc) or exc.__class__.__name__,
                    "passed": False,
                    "quality_score": 0.0,
                    "reject_reasons": [f"合成失败: {exc}"],
                }
            )
            continue

        wav_bytes = _pcm_to_wav(pcm, rate)
        _atomic_write_bytes(audio_path, wav_bytes)
        candidates.append(build_candidate(seed, pcm, rate))

    screened = score_and_filter_candidates(candidates)
    merged: list[dict[str, Any]] = []
    for candidate in screened["kept"] + screened["rejected"]:
        item = dict(candidate)
        metrics = item.pop("metrics", None)
        if isinstance(metrics, dict):
            item.update(metrics)
        item.pop("valid", None)
        merged.append(item)
    merged.sort(key=lambda item: int(item.get("seed") or 0))

    manifest = {
        "schema_version": 1,
        "generator": "scripts/refine_voice_design.py",
        "origin_type": _ORIGIN_TYPE,
        "cfg_scale": DESIGN_CFG_SCALE,
        "voice_id": voice_id,
        "name": _text(persona.get("name")),
        "updated_at": _utc_now(),
        "seed_count": seed_count,
        "candidates": merged,
    }
    _atomic_write_json(_manifest_path(output_dir, voice_id), manifest)
    return manifest


def collect_review_groups(
    personas: Sequence[dict[str, Any]], output_dir: Path
) -> list[dict[str, Any]]:
    """Build review groups from every manifest already on disk."""
    groups: list[dict[str, Any]] = []
    for persona in personas:
        voice_id = _text(persona.get("voice_id"))
        manifest = _load_manifest(output_dir, voice_id)
        if not manifest:
            continue
        candidates = []
        for item in manifest.get("candidates") or []:
            if not isinstance(item, dict) or not item.get("file"):
                continue
            file_name = Path(str(item.get("file"))).name
            audio_path = _candidate_dir(output_dir, voice_id) / file_name
            if not audio_path.is_file():
                continue
            candidate = dict(item)
            candidate["audio"] = f"candidates/{voice_id}/{file_name}"
            candidates.append(candidate)
        if not candidates:
            continue
        groups.append(
            {
                "voice_id": voice_id,
                "name": _text(persona.get("name")),
                "description": _text(persona.get("description")),
                "gender": _text(persona.get("gender")),
                "age": _text(persona.get("age")),
                "category": _text(persona.get("category")),
                "pack_name": _text(persona.get("pack_name")),
                "timbre_tags": _as_text_list(persona.get("timbre_tags")),
                "persona_tags": _as_text_list(persona.get("persona_tags")),
                "genres": _as_text_list(persona.get("genres")),
                "sample_text": _text(persona.get("sample_text")),
                "cfg_scale": DESIGN_CFG_SCALE,
                "candidates": candidates,
            }
        )
    return groups


async def run_generate(
    personas: Sequence[dict[str, Any]],
    *,
    all_personas: Sequence[dict[str, Any]],
    output_dir: Path,
    server_url: str,
    seed_count: int,
    force: bool,
    ffmpeg_bin: str,
) -> int:
    import httpx  # noqa: PLC0415 - lazy for pure-function imports

    output_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"阶段 A：为 {len(personas)} 个人设各生成 {seed_count} 个 Seed"
        f"（cfg_scale={DESIGN_CFG_SCALE:.1f}）..."
    )
    total_passed = 0
    total_rejected = 0
    failures = 0
    async with httpx.AsyncClient(
        base_url=server_url.rstrip("/"),
        trust_env=False,
        timeout=600.0,
    ) as client:
        for index, persona in enumerate(personas, 1):
            voice_id = _text(persona.get("voice_id"))
            print(f"[{index}/{len(personas)}] {persona.get('name')} ({voice_id})")
            manifest = await _generate_one(
                client,
                persona,
                output_dir=output_dir,
                seed_count=seed_count,
                force=force,
                ffmpeg_bin=ffmpeg_bin,
            )
            passed = sum(
                1 for item in manifest.get("candidates", []) if item.get("passed")
            )
            rejected = len(manifest.get("candidates", [])) - passed
            total_passed += passed
            total_rejected += rejected
            if passed == 0:
                failures += 1
            print(f"  初筛通过 {passed} 个，剔除 {rejected} 个")

    groups = collect_review_groups(all_personas, output_dir)
    review_path = write_review_html(output_dir, groups)
    print(
        f"\n候选合计：通过 {total_passed} 个，剔除 {total_rejected} 个。"
        f"盲选页面：{review_path}"
    )
    if failures:
        print(f"警告：{failures} 个分组没有任何候选通过初筛。", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# Bake stage B
# ---------------------------------------------------------------------------
def _load_selections(path: Path) -> list[dict[str, Any]]:
    payload = _read_json(path)
    if payload is None:
        raise RefineError(f"无法读取选择文件：{path}")
    if isinstance(payload, list):
        raw = payload
    elif isinstance(payload, dict):
        raw = payload.get("selections") or payload.get("selected") or []
    else:
        raw = []
    if not isinstance(raw, list):
        raise RefineError("selected_seeds.json 格式不正确")

    selections: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        voice_id = _text(item.get("voice_id") or item.get("voiceId"))
        seed = item.get("seed")
        if not voice_id or seed is None:
            continue
        try:
            seed = int(seed)
        except (TypeError, ValueError):
            continue
        key = (voice_id, seed)
        if key in seen:
            continue
        seen.add(key)
        entry = dict(item)
        entry["voice_id"] = voice_id
        entry["seed"] = seed
        selections.append(entry)
    return selections


def _breeze_candidates(
    payload: dict[str, Any], voice_id: str, voices_dir: Path
) -> list[Path]:
    names = [voice_id]
    for key in ("voice_id", "id", "name"):
        value = _text(payload.get(key)) if isinstance(payload, dict) else ""
        if value and SAFE_VOICE_ID_RE.fullmatch(value) and value not in names:
            names.append(value)
    candidates: list[Path] = []
    for key in ("breeze_path", "breeze_file", "path", "file"):
        raw = _text(payload.get(key)) if isinstance(payload, dict) else ""
        if raw:
            path = Path(raw).expanduser()
            candidates.append(path if path.is_absolute() else voices_dir / path)
    for name in names:
        candidates.append(voices_dir / f"{name}.breeze")
    unique: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


async def _collect_breeze_file(
    payload: dict[str, Any],
    voice_id: str,
    *,
    voices_dir: Path,
    timeout: float = 20.0,
) -> Path:
    candidates = _breeze_candidates(payload, voice_id, voices_dir)
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        for path in candidates:
            try:
                if path.is_file() and path.stat().st_size > 0:
                    return path
            except OSError:
                continue
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.25)
    hint = ", ".join(str(path) for path in candidates[:6])
    raise RefineError(
        "breeze-server 已注册音色，但未找到对应的 .breeze 文件。"
        f"已尝试：{hint}。请确认 --voices-dir 与服务端一致。"
    )


async def _register_voice(
    client: Any,
    persona: dict[str, Any],
    pcm: bytes,
    seed: int,
    *,
    sample_rate: int,
    voices_dir: Path,
    timeout: float = 600.0,
) -> tuple[bytes, dict[str, Any]]:
    from app.pipeline import audio_post  # noqa: PLC0415 - core, but lazy for tests

    voice_id = _text(persona.get("voice_id"))
    metadata = {
        "voice_id": voice_id,
        "voice_type": "personal",
        "display_name": _text(persona.get("name")),
        "origin_type": _ORIGIN_TYPE,
        "design_seed": seed,
        "cfg_scale": DESIGN_CFG_SCALE,
        "gender": _text(persona.get("gender")),
        "age": _text(persona.get("age")),
        "category": _text(persona.get("category")),
        "language": _text(persona.get("language")),
        "is_narrator": str(bool(persona.get("is_narrator"))).lower(),
        "timbre_tags": "、".join(_as_text_list(persona.get("timbre_tags"))),
        "persona_tags": "、".join(_as_text_list(persona.get("persona_tags"))),
        "genres": "、".join(_as_text_list(persona.get("genres"))),
        "pack_name": _text(persona.get("pack_name")),
        "pack_ids": ",".join(_as_text_list(persona.get("pack_ids"))),
        "sample_text": _text(persona.get("sample_text")),
    }
    files = {
        "ref_audio": (
            "reference.wav",
            audio_post.pcm_to_wav_bytes(pcm, sample_rate),
            "audio/wav",
        ),
        "ref_text": (None, _text(persona.get("sample_text"))),
        "name": (None, voice_id),
        "description": (None, _text(persona.get("description"))),
        "metadata": (None, json.dumps(metadata, ensure_ascii=False)),
    }
    response = await client.post("/v1/voices", files=files, timeout=timeout)
    response.raise_for_status()
    payload: dict[str, Any] = {}
    if response.content:
        try:
            body = response.json()
            if isinstance(body, dict):
                payload = body
        except ValueError:
            payload = {}
    breeze_path = await _collect_breeze_file(
        payload, voice_id, voices_dir=voices_dir
    )
    return breeze_path.read_bytes(), payload


def _build_meta_entry(
    persona: dict[str, Any],
    *,
    seed: int,
    duration_ms: int,
    rms_dbfs: float,
    base_cps: float,
    breeze_bytes: bytes,
    sample_bytes: bytes,
    breeze_file: str,
    sample_file: str,
) -> dict[str, Any]:
    fields = (
        "voice_id",
        "name",
        "description",
        "gender",
        "age",
        "category",
        "language",
        "is_narrator",
        "timbre_tags",
        "persona_tags",
        "genres",
        "pack_name",
        "pack_ids",
        "origin_type",
        "sample_text",
    )
    entry = {field: persona.get(field) for field in fields}
    entry.update(
        {
            "design_seed": int(seed),
            "cfg_scale": DESIGN_CFG_SCALE,
            "base_cps": base_cps,
            "duration_ms": int(duration_ms),
            "rms_dbfs": round(float(rms_dbfs), 2),
            "breeze_file": breeze_file,
            "sample_file": sample_file,
            "breeze_sha256": _sha256(breeze_bytes),
            "breeze_size_bytes": len(breeze_bytes),
            "sample_sha256": _sha256(sample_bytes),
            "sample_size_bytes": len(sample_bytes),
            "created_at": _utc_now(),
        }
    )
    return entry


def _meta_by_id(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    voices = payload.get("voices") if isinstance(payload, dict) else None
    result: dict[str, dict[str, Any]] = {}
    for entry in voices or []:
        if isinstance(entry, dict) and _text(entry.get("voice_id")):
            result[_text(entry["voice_id"])] = entry
    return result


def _read_meta(output_dir: Path) -> dict[str, Any]:
    payload = _read_json(output_dir / "meta.json", {})
    return payload if isinstance(payload, dict) else {}


def _write_meta(
    output_dir: Path,
    ordered_ids: Sequence[str],
    meta_by_id: dict[str, dict[str, Any]],
) -> None:
    voices = [meta_by_id[voice_id] for voice_id in ordered_ids if voice_id in meta_by_id]
    _atomic_write_json(
        output_dir / "meta.json",
        {
            "schema_version": 1,
            "generator": "scripts/refine_voice_design.py",
            "origin_type": _ORIGIN_TYPE,
            "updated_at": _utc_now(),
            "voices": voices,
        },
    )


def _is_baked(
    output_dir: Path,
    voice_id: str,
    meta_by_id: dict[str, dict[str, Any]],
    seed: int | None = None,
) -> bool:
    entry = meta_by_id.get(voice_id)
    if entry is None or entry.get("base_cps") in (None, ""):
        return False
    if seed is not None and int(entry.get("design_seed") or -1) != int(seed):
        return False
    return all(
        path.is_file() and path.stat().st_size > 0
        for path in (
            output_dir / "breeze" / f"{voice_id}.breeze",
            output_dir / "samples" / f"{voice_id}.opus",
        )
    )


def _audio_cps(text: str, duration_ms: int) -> float:
    if duration_ms <= 0:
        return 0.0
    return round(effective_char_count(text) / (float(duration_ms) / 1000.0), 2)


async def run_bake(
    selections: Sequence[dict[str, Any]],
    *,
    personas: Sequence[dict[str, Any]],
    output_dir: Path,
    voices_dir: Path,
    server_url: str,
    ffmpeg_bin: str,
    force: bool,
    dry_run: bool,
) -> int:
    import httpx  # noqa: PLC0415 - lazy for pure-function imports

    by_id = {_text(persona.get("voice_id")): persona for persona in personas}
    ordered_ids = [_text(persona.get("voice_id")) for persona in personas]
    meta_by_id = _meta_by_id(_read_meta(output_dir))

    pending: list[tuple[dict[str, Any], dict[str, Any], int]] = []
    skipped = 0
    missing: list[str] = []
    for selection in selections:
        voice_id = _text(selection.get("voice_id"))
        persona = by_id.get(voice_id)
        if persona is None:
            missing.append(voice_id)
            continue
        seed = int(selection.get("seed"))
        if not force and _is_baked(output_dir, voice_id, meta_by_id, seed):
            skipped += 1
            continue
        pending.append((persona, selection, seed))

    if dry_run:
        print(f"=== 固化清单（dry-run，共 {len(pending)} 个）===")
        for persona, _selection, seed in pending:
            print(
                f"  {persona['voice_id']:<40} {persona['name']:<18} seed={seed}"
            )
        if missing:
            print(f"未知 voice_id：{', '.join(missing)}", file=sys.stderr)
        print(f"已固化跳过 {skipped} 个。dry-run 未发起任何请求。")
        return 1 if missing else 0

    if missing:
        print(f"错误：未知 voice_id：{', '.join(missing)}", file=sys.stderr)
        return 1
    if not pending:
        _write_meta(output_dir, ordered_ids, meta_by_id)
        print("没有待固化条目，meta.json 已同步。")
        return 0

    try:
        from app.pipeline import audio_post  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - clear early failure
        print(
            f"错误：无法加载音频后处理模块：{exc}。"
            f"请确认已安装依赖（{_INSTALL_HINT}）。",
            file=sys.stderr,
        )
        return 1

    failures: dict[str, str] = {}
    successes: list[str] = []
    async with httpx.AsyncClient(
        base_url=server_url.rstrip("/"),
        trust_env=False,
        timeout=600.0,
    ) as client:
        for index, (persona, selection, seed) in enumerate(pending, 1):
            voice_id = _text(persona.get("voice_id"))
            print(f"[{index}/{len(pending)}] 固化 {persona['name']}（{voice_id}）seed={seed} ...")
            try:
                pcm: bytes = b""
                sample_rate = 24000
                audio_path = _text(
                    selection.get("candidate_audio")
                    or selection.get("audio")
                    or selection.get("file")
                )
                if audio_path:
                    path = Path(audio_path)
                    if not path.is_absolute():
                        path = output_dir / path
                    if path.is_file():
                        pcm, sample_rate = pcm_from_audio(path.read_bytes(), 24000, ffmpeg_bin)
                if not pcm:
                    raw = await _post_design_audio(client, persona, seed)
                    pcm, sample_rate = pcm_from_audio(raw, 24000, ffmpeg_bin)
                if not pcm:
                    raise RefineError("没有可固化的 PCM 音频")

                breeze_bytes, _payload = await _register_voice(
                    client,
                    persona,
                    pcm,
                    seed,
                    sample_rate=sample_rate,
                    voices_dir=voices_dir,
                )
                if not breeze_bytes:
                    raise RefineError("breeze-server 产出的 .breeze 为空")

                opus_bytes = audio_post.postprocess_pcm_to_opus(
                    pcm,
                    sample_rate=sample_rate,
                    bitrate="48k",
                    ffmpeg_bin=ffmpeg_bin,
                )
                duration_ms = audio_post.ogg_opus_duration_ms(opus_bytes)
                if not isinstance(duration_ms, int) or duration_ms <= 0:
                    duration_ms = audio_post.opus_duration_ms(
                        opus_bytes, sample_rate=sample_rate, ffmpeg_bin=ffmpeg_bin
                    )
                opus_pcm = audio_post.decode_audio_to_pcm(
                    opus_bytes, sample_rate, ffmpeg_bin
                )
                opus_rms = audio_post.measure_rms_dbfs(
                    audio_post.trim_pcm_silence_for_measurement(opus_pcm, sample_rate)
                    or opus_pcm
                )
                base_cps = _audio_cps(
                    _text(persona.get("sample_text")), duration_ms
                )

                breeze_target = output_dir / "breeze" / f"{voice_id}.breeze"
                sample_target = output_dir / "samples" / f"{voice_id}.opus"
                _atomic_write_bytes(breeze_target, breeze_bytes)
                _atomic_write_bytes(sample_target, opus_bytes)
                meta_by_id[voice_id] = _build_meta_entry(
                    persona,
                    seed=seed,
                    duration_ms=duration_ms,
                    rms_dbfs=opus_rms,
                    base_cps=base_cps,
                    breeze_bytes=breeze_bytes,
                    sample_bytes=opus_bytes,
                    breeze_file=breeze_target.relative_to(output_dir).as_posix(),
                    sample_file=sample_target.relative_to(output_dir).as_posix(),
                )
                _write_meta(output_dir, ordered_ids, meta_by_id)
                successes.append(voice_id)
                print(
                    f"  完成：base_cps={base_cps} "
                    f"时长={duration_ms / 1000:.2f}s"
                )
            except Exception as exc:  # noqa: BLE001 - one voice must not stop a batch
                failures[voice_id] = str(exc) or exc.__class__.__name__
                print(f"  失败：{failures[voice_id]}", file=sys.stderr)

    print(
        f"\n完成：成功 {len(successes)} 个，失败 {len(failures)} 个，"
        f"已固化跳过 {skipped} 个。"
    )
    for voice_id, reason in failures.items():
        print(f"  - {voice_id}：{reason}", file=sys.stderr)
    return 1 if failures else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def resolve_runtime(args: argparse.Namespace) -> tuple[Path, Path, str, str]:
    """Resolve output dir, voices dir, server URL and FFmpeg binary."""
    output_dir = Path(args.output_dir).expanduser()
    config = None
    try:
        from app.config import load_config  # noqa: PLC0415

        config = load_config()
    except Exception:  # noqa: BLE001 - config is optional for pure helpers
        config = None

    if args.voices_dir:
        voices_dir = Path(args.voices_dir).expanduser()
    elif config is not None and hasattr(config, "resolved_voices_dir"):
        voices_dir = config.resolved_voices_dir()
    else:
        voices_dir = _REPO_ROOT / "voices"

    server_url = (
        _text(args.server_url)
        or _text(getattr(config, "breeze_server_url", ""))
        or DEFAULT_SERVER_URL
    )
    ffmpeg_bin = _text(args.ffmpeg_bin) or _text(getattr(config, "ffmpeg_bin", ""))
    return output_dir, Path(voices_dir), server_url, ffmpeg_bin


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Multi-seed Breeze TTS 2 voice-design factory: generate candidates, "
            "screen acoustically, blind-review in HTML and bake the picks."
        )
    )
    parser.add_argument(
        "--personas",
        default=str(DEFAULT_PERSONAS_PATH),
        help=f"Persona matrix JSON path (default: {DEFAULT_PERSONAS_PATH})",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Intermediate output directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--generate",
        action="store_true",
        help="Stage A: synthesize N seeds per persona and refresh review.html",
    )
    parser.add_argument(
        "--bake-selected",
        metavar="SELECTED_SEEDS_JSON",
        default="",
        help="Stage B: bake only the human-selected seeds",
    )
    parser.add_argument(
        "--seeds",
        type=int,
        default=DEFAULT_SEEDS,
        help=f"Seeds per persona for --generate (default: {DEFAULT_SEEDS})",
    )
    parser.add_argument(
        "--only",
        default="",
        help="Comma separated voice_id / name / 1-based index selectors",
    )
    parser.add_argument(
        "--server-url",
        default=None,
        help="Local breeze-server base URL (default: breeze_server_url from config)",
    )
    parser.add_argument(
        "--voices-dir",
        default=None,
        help="breeze-server voices directory (default: resolved_voices_dir())",
    )
    parser.add_argument(
        "--ffmpeg-bin",
        default=None,
        help="FFmpeg executable (default: ffmpeg_bin from config)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate candidates / re-bake voices that already exist",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the bake plan without any network or disk writes",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.generate and not args.bake_selected:
        parser.print_help()
        return 2

    try:
        all_personas = load_personas(args.personas)
    except PersonaError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    output_dir, voices_dir, server_url, ffmpeg_bin = resolve_runtime(args)

    try:
        selected = select_personas(all_personas, args.only)
    except ValueError as exc:
        parser.error(str(exc))

    if args.generate:
        return asyncio.run(
            run_generate(
                selected,
                all_personas=all_personas,
                output_dir=output_dir,
                server_url=server_url,
                seed_count=max(1, min(MAX_SELECTABLE_SEEDS, int(args.seeds))),
                force=bool(args.force),
                ffmpeg_bin=ffmpeg_bin,
            )
        )

    try:
        selections = _load_selections(Path(args.bake_selected).expanduser())
    except RefineError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    if not selections:
        print(f"错误：{args.bake_selected} 中没有有效的 selections", file=sys.stderr)
        return 1
    return asyncio.run(
        run_bake(
            selections,
            personas=all_personas,
            output_dir=output_dir,
            voices_dir=voices_dir,
            server_url=server_url,
            ffmpeg_bin=ffmpeg_bin,
            force=bool(args.force),
            dry_run=bool(args.dry_run),
        )
    )


if __name__ == "__main__":
    sys.exit(main())
