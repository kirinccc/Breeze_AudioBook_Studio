#!/usr/bin/env python3
"""Harvest neutral ``edge-tts`` seeds into Breeze ``.breeze`` voices.

This is the Batch 4 "track one" factory: it reads
``scripts/voice_factory_presets/neural_skeletons.json``, synthesizes every
neutral reference take with the optional ``edge-tts`` dependency, cleans the
audio through :mod:`app.pipeline.audio_post`, registers the take with a local
``breeze-server`` and stores the standard intermediate layout::

    <output_dir>/breeze/<voice_id>.breeze
    <output_dir>/samples/<voice_id>.opus
    <output_dir>/meta.json

Typical usage::

    pip install -e .[factory]
    python scripts/harvest_neural_voices.py --dry-run
    python scripts/harvest_neural_voices.py --output-dir data/voice_factory/neural_seed
    python scripts/harvest_neural_voices.py --only reg_m_yunxi_narrator_01

``edge-tts`` and ``httpx`` are imported lazily so importing this module (and
running the pure-function unit tests) never depends on the optional factory
extras.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import re
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Sequence

# Running ``python scripts/harvest_neural_voices.py`` puts ``scripts/`` on
# sys.path; make the repository root importable as well.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

SKELETONS_FILENAME = "neural_skeletons.json"
DEFAULT_SKELETONS_PATH = (
    _REPO_ROOT / "scripts" / "voice_factory_presets" / SKELETONS_FILENAME
)
DEFAULT_OUTPUT_DIR = _REPO_ROOT / "data" / "voice_factory" / "neural_seed"
DEFAULT_SERVER_URL = "http://127.0.0.1:8080"

# Duration and loudness acceptance window for both the reference take and the
# final 48 kHz Opus sample.
MIN_DURATION_MS = 5000
MAX_DURATION_MS = 10500
MIN_RMS_DBFS = -34.0
MAX_RMS_DBFS = -8.0

# The factory deliberately serializes/rate-limits edge-tts requests.  A tiny
# random jitter keeps bursts from lining up when retries collide.
RATE_MIN_INTERVAL_SEC = 0.5
RATE_MAX_INTERVAL_SEC = 1.5
DEFAULT_RETRIES = 4
RETRY_BASE_DELAY_SEC = 2.0
RETRY_MAX_DELAY_SEC = 30.0

# Same rule as ``VoiceStore.is_safe_voice_id``; duplicated so this script stays
# importable without loading the whole Studio app stack.
SAFE_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PITCH_RE = re.compile(r"^([+-]\d+)Hz$")
RATE_RE = re.compile(r"^([+-]\d+)%$")

SAMPLE_TEXT_MIN_CHARS = 30
SAMPLE_TEXT_MAX_CHARS = 38
_FORBIDDEN_SAMPLE_MARKERS = (
    "！",
    "!",
    "怒吼",
    "咆哮",
    "尖叫",
    "哭喊",
    "呜咽",
    "狂笑",
    "大骂",
)

_GENDERS = {"M", "F", "U"}
_AGES = {"child", "youth", "adult", "middle", "elder"}
_CATEGORIES = {"narrator", "character"}
_ORIGIN_TYPES = {"neural_seed"}

_REQUIRED_TEXT_FIELDS = (
    "voice_id",
    "name",
    "description",
    "gender",
    "age",
    "category",
    "language",
    "edge_voice",
    "pitch",
    "rate",
    "sample_text",
    "pack_name",
    "origin_type",
)
_REQUIRED_LIST_FIELDS = (
    "timbre_tags",
    "persona_tags",
    "genres",
    "pack_ids",
)

_INSTALL_HINT = "pip install -e .[factory]"


class HarvestError(RuntimeError):
    """Base error for a clean, actionable CLI failure."""


class SkeletonError(HarvestError):
    """The preset JSON is missing or invalid."""


class QualityError(HarvestError):
    """A synthesized sample failed the duration/loudness gate."""


class EdgeTTSUnavailable(HarvestError):
    """``edge-tts`` is not installed in the active environment."""


# ---------------------------------------------------------------------------
# Pure helpers (offline unit-test surface)
# ---------------------------------------------------------------------------
def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _as_text_list(value: Any) -> list[str]:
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


def parse_pitch(value: Any) -> int:
    """Return the signed Hz offset encoded in an ``edge-tts`` pitch value."""
    match = PITCH_RE.fullmatch(_text(value))
    if not match:
        raise ValueError(f"pitch 必须形如 '+0Hz'，实际为 {value!r}")
    return int(match.group(1))


def parse_rate(value: Any) -> int:
    """Return the signed percent offset encoded in an ``edge-tts`` rate value."""
    match = RATE_RE.fullmatch(_text(value))
    if not match:
        raise ValueError(f"rate 必须形如 '+0%'，实际为 {value!r}")
    return int(match.group(1))


def compute_base_cps(sample_text: str, duration_ms: int) -> float:
    """Compute effective characters per second for a sample take."""
    if duration_ms <= 0:
        raise ValueError("duration_ms must be positive")
    chars = effective_char_count(sample_text)
    return round(chars / (float(duration_ms) / 1000.0), 2)


def check_sample_quality(duration_ms: int, rms_dbfs: float) -> list[str]:
    """Return a list of human-readable duration/loudness violations."""
    issues: list[str] = []
    if not (MIN_DURATION_MS <= duration_ms <= MAX_DURATION_MS):
        issues.append(
            f"时长 {duration_ms / 1000:.2f}s 超出 "
            f"{MIN_DURATION_MS / 1000:.1f}-{MAX_DURATION_MS / 1000:.1f}s"
        )
    if not (MIN_RMS_DBFS <= rms_dbfs <= MAX_RMS_DBFS):
        issues.append(
            f"RMS {rms_dbfs:.1f} dBFS 超出 "
            f"{MIN_RMS_DBFS:.1f}-{MAX_RMS_DBFS:.1f} dBFS"
        )
    return issues


def validate_skeleton(entry: Any) -> list[str]:
    """Validate one skeleton entry; returns a list of field errors."""
    if not isinstance(entry, dict):
        return ["条目必须是 JSON 对象"]

    errors: list[str] = []
    for field in _REQUIRED_TEXT_FIELDS:
        if not _text(entry.get(field)):
            errors.append(f"缺少字段 {field}")

    voice_id = _text(entry.get("voice_id"))
    if voice_id and not SAFE_VOICE_ID_RE.fullmatch(voice_id):
        errors.append(f"voice_id 不合法: {voice_id!r}")

    gender = _text(entry.get("gender")).upper()
    if gender and gender not in _GENDERS:
        errors.append(f"gender 必须是 M/F/U，实际为 {gender!r}")
    age = _text(entry.get("age")).lower()
    if age and age not in _AGES:
        errors.append(f"age 不合法: {age!r}")
    category = _text(entry.get("category")).lower()
    if category and category not in _CATEGORIES:
        errors.append(f"category 必须是 narrator/character，实际为 {category!r}")
    origin_type = _text(entry.get("origin_type"))
    if origin_type and origin_type not in _ORIGIN_TYPES:
        errors.append(f"origin_type 必须是 neural_seed，实际为 {origin_type!r}")

    if not isinstance(entry.get("is_narrator"), bool):
        errors.append("is_narrator 必须是布尔值")

    for field in _REQUIRED_LIST_FIELDS:
        values = _as_text_list(entry.get(field))
        if not values:
            errors.append(f"{field} 必须是非空字符串列表")
        elif field == "pack_ids" and "core_starter" not in values:
            errors.append("pack_ids 必须包含 core_starter")

    pack_ids = _as_text_list(entry.get("pack_ids"))
    pack_name = _text(entry.get("pack_name"))
    if pack_name and pack_ids and pack_name not in pack_ids:
        errors.append("pack_name 必须出现在 pack_ids 中")

    pitch = _text(entry.get("pitch"))
    if pitch:
        try:
            offset = parse_pitch(pitch)
        except ValueError as exc:
            errors.append(str(exc))
        else:
            if not -6 <= offset <= 6:
                errors.append(f"pitch 必须限制在 [-6Hz, +6Hz]，实际为 {pitch}")

    rate = _text(entry.get("rate"))
    if rate:
        try:
            parse_rate(rate)
        except ValueError as exc:
            errors.append(str(exc))

    sample_text = _text(entry.get("sample_text"))
    if sample_text:
        chars = effective_char_count(sample_text)
        if not (SAMPLE_TEXT_MIN_CHARS <= chars <= SAMPLE_TEXT_MAX_CHARS):
            errors.append(
                f"sample_text 必须为 {SAMPLE_TEXT_MIN_CHARS}-"
                f"{SAMPLE_TEXT_MAX_CHARS} 字中性演播范文，实际 {chars} 字"
            )
        for marker in _FORBIDDEN_SAMPLE_MARKERS:
            if marker in sample_text:
                errors.append(f"sample_text 含有强情绪标记 {marker!r}")
                break

    return errors


def validate_skeletons(entries: Sequence[Any]) -> None:
    """Raise :class:`SkeletonError` when any entry is invalid."""
    problems: list[str] = []
    for index, entry in enumerate(entries, 1):
        voice_id = _text(entry.get("voice_id")) if isinstance(entry, dict) else ""
        for error in validate_skeleton(entry):
            prefix = f"第 {index} 条"
            if voice_id:
                prefix += f"（{voice_id}）"
            problems.append(f"{prefix}: {error}")
    if problems:
        raise SkeletonError("预设校验失败：\n  - " + "\n  - ".join(problems))


def load_skeletons(
    path: str | Path | None = None, *, validate: bool = True
) -> list[dict[str, Any]]:
    """Load the neural skeleton presets from *path* (defaults to this repo)."""
    skeletons_path = Path(path) if path is not None else DEFAULT_SKELETONS_PATH
    try:
        payload = json.loads(skeletons_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SkeletonError(f"无法读取预设文件 {skeletons_path}: {exc}") from exc
    except ValueError as exc:
        raise SkeletonError(f"预设文件不是合法 JSON {skeletons_path}: {exc}") from exc

    if isinstance(payload, dict):
        payload = payload.get("voices") or payload.get("skeletons")
    if not isinstance(payload, list) or not all(
        isinstance(item, dict) for item in payload
    ):
        raise SkeletonError("预设文件必须是对象数组，或包含 voices 数组的对象")
    entries = [dict(item) for item in payload]
    if validate:
        validate_skeletons(entries)
    return entries


def select_skeletons(
    entries: Sequence[dict[str, Any]], only: str = ""
) -> list[dict[str, Any]]:
    """Filter presets by comma separated id/name/1-based index selectors."""
    selectors = [item.strip() for item in (only or "").split(",") if item.strip()]
    if not selectors:
        return list(entries)

    by_id = {_text(entry.get("voice_id")): entry for entry in entries}
    by_name = {_text(entry.get("name")): entry for entry in entries}
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    unknown: list[str] = []
    for selector in selectors:
        entry: dict[str, Any] | None = None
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


def is_complete(
    output_dir: Path,
    skeleton: dict[str, Any],
    meta_by_id: dict[str, dict[str, Any]],
) -> bool:
    """True when both artifacts and a meta entry already exist."""
    voice_id = _text(skeleton.get("voice_id"))
    if not voice_id:
        return False
    breeze_path = output_dir / "breeze" / f"{voice_id}.breeze"
    sample_path = output_dir / "samples" / f"{voice_id}.opus"
    entry = meta_by_id.get(voice_id)
    if entry is None or entry.get("base_cps") in (None, ""):
        return False
    return all(
        path.is_file() and path.stat().st_size > 0
        for path in (breeze_path, sample_path)
    )


# ---------------------------------------------------------------------------
# File helpers
# ---------------------------------------------------------------------------
def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"))


def read_meta(output_dir: Path) -> dict[str, Any]:
    """Read ``meta.json`` if present; invalid files are treated as empty."""
    path = output_dir / "meta.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _meta_by_id(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    voices = payload.get("voices") if isinstance(payload, dict) else None
    if not isinstance(voices, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for entry in voices:
        if isinstance(entry, dict):
            voice_id = _text(entry.get("voice_id"))
            if voice_id:
                result[voice_id] = entry
    return result


def write_meta(
    output_dir: Path,
    ordered_ids: Sequence[str],
    meta_by_id: dict[str, dict[str, Any]],
) -> None:
    """Write ``meta.json`` in skeleton order (only harvested entries)."""
    voices = [
        meta_by_id[voice_id]
        for voice_id in ordered_ids
        if voice_id in meta_by_id
    ]
    payload = {
        "schema_version": 1,
        "generator": "scripts/harvest_neural_voices.py",
        "origin_type": "neural_seed",
        "updated_at": _utc_now(),
        "voices": voices,
    }
    _atomic_write_json(output_dir / "meta.json", payload)


def build_meta_entry(
    skeleton: dict[str, Any],
    *,
    duration_ms: int,
    rms_dbfs: float,
    base_cps: float,
    breeze_bytes: bytes,
    sample_bytes: bytes,
    breeze_file: str,
    sample_file: str,
) -> dict[str, Any]:
    """Build one registry-shaped ``meta.json`` voice entry."""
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
        "edge_voice",
        "pitch",
        "rate",
        "sample_text",
    )
    entry = {field: skeleton.get(field) for field in fields}
    entry.update(
        {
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


# ---------------------------------------------------------------------------
# Optional dependency / app imports (kept lazy on purpose)
# ---------------------------------------------------------------------------
def load_edge_tts() -> Any:
    """Import ``edge-tts`` lazily, with a clear install hint when missing."""
    try:
        import edge_tts  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001 - ImportError or a broken install
        raise EdgeTTSUnavailable(
            f"缺少可选依赖 edge-tts。请先运行 `{_INSTALL_HINT}` 安装后再执行本脚本。"
        ) from exc
    return edge_tts


def _audio_post() -> Any:
    """Import the shared FFmpeg helpers lazily."""
    from app.pipeline import audio_post  # noqa: PLC0415

    return audio_post


def _load_config() -> Any:
    try:
        from app.config import load_config  # noqa: PLC0415

        return load_config()
    except Exception:  # noqa: BLE001 - config is optional for pure helpers
        return None


# ---------------------------------------------------------------------------
# Rate limiting + retries
# ---------------------------------------------------------------------------
class RequestPacer:
    """Serialize request starts with a random 0.5-1.5 s interval."""

    def __init__(
        self,
        min_interval: float = RATE_MIN_INTERVAL_SEC,
        max_interval: float = RATE_MAX_INTERVAL_SEC,
    ) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self.max_interval = max(self.min_interval, float(max_interval))
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            interval = random.uniform(self.min_interval, self.max_interval)
            target = self._last + interval
            now = time.monotonic()
            if target > now:
                await asyncio.sleep(target - now)
            self._last = time.monotonic()


async def _with_retries(
    operation: Callable[[], Any],
    *,
    retries: int = DEFAULT_RETRIES,
    base_delay: float = RETRY_BASE_DELAY_SEC,
    max_delay: float = RETRY_MAX_DELAY_SEC,
    label: str = "请求",
) -> Any:
    """Await *operation* with exponential backoff on transient failures."""
    attempts = max(1, int(retries))
    for attempt in range(1, attempts + 1):
        try:
            return await operation()
        except HarvestError:
            raise
        except Exception as exc:  # noqa: BLE001 - edge-tts network/403 errors
            if attempt >= attempts:
                raise
            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            delay += random.uniform(0.0, 0.5)
            print(
                f"  {label} 第 {attempt}/{attempts} 次失败：{exc}；"
                f"{delay:.1f}s 后指数退避重试",
                file=sys.stderr,
            )
            await asyncio.sleep(delay)
    raise HarvestError(f"{label} 重试耗尽")  # pragma: no cover - defensive


# ---------------------------------------------------------------------------
# edge-tts synthesis
# ---------------------------------------------------------------------------
async def synthesize_edge_mp3(
    skeleton: dict[str, Any],
    target: Path,
    *,
    pacer: RequestPacer,
    retries: int = DEFAULT_RETRIES,
) -> Path:
    """Synthesize one neutral take with edge-tts and save it as MP3."""
    edge_tts = load_edge_tts()
    voice = _text(skeleton.get("edge_voice"))
    sample_text = _text(skeleton.get("sample_text"))

    async def attempt() -> Path:
        await pacer.wait()
        try:
            target.unlink()
        except OSError:
            pass
        communicate = edge_tts.Communicate(
            sample_text,
            voice,
            rate=_text(skeleton.get("rate")) or "+0%",
            pitch=_text(skeleton.get("pitch")) or "+0Hz",
        )
        await communicate.save(str(target))
        if not target.is_file() or target.stat().st_size <= 0:
            raise HarvestError("edge-tts 未返回音频数据")
        return target

    return await _with_retries(
        attempt,
        retries=retries,
        label=f"edge-tts({voice})",
    )


# ---------------------------------------------------------------------------
# breeze-server registration
# ---------------------------------------------------------------------------
def _breeze_candidates(
    payload: dict[str, Any], voice_id: str, voices_dir: Path
) -> list[Path]:
    names: list[str] = [voice_id]
    for key in ("voice_id", "id", "name"):
        value = _text(payload.get(key)) if isinstance(payload, dict) else ""
        if value and SAFE_VOICE_ID_RE.fullmatch(value) and value not in names:
            names.append(value)

    candidates: list[Path] = []
    for key in ("breeze_path", "breeze_file", "path", "file"):
        raw = _text(payload.get(key)) if isinstance(payload, dict) else ""
        if not raw:
            continue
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


async def register_voice_with_breeze_server(
    skeleton: dict[str, Any],
    wav_bytes: bytes,
    *,
    server_url: str,
    voice_id: str,
    timeout: float = 600.0,
) -> dict[str, Any]:
    """POST one reference WAV to ``/v1/voices`` and return the JSON response."""
    import httpx  # noqa: PLC0415 - core dependency, imported lazily for symmetry

    metadata = {
        "voice_id": voice_id,
        "voice_type": "personal",
        "origin_type": _text(skeleton.get("origin_type")) or "neural_seed",
        "edge_voice": _text(skeleton.get("edge_voice")),
        "pitch": _text(skeleton.get("pitch")),
        "rate": _text(skeleton.get("rate")),
        "language": _text(skeleton.get("language")),
        "category": _text(skeleton.get("category")),
        "pack_name": _text(skeleton.get("pack_name")),
    }
    files = {
        "ref_audio": ("reference.wav", wav_bytes, "audio/wav"),
        "ref_text": (None, _text(skeleton.get("sample_text"))),
        "name": (None, voice_id),
        "description": (None, _text(skeleton.get("description"))),
        "metadata": (None, json.dumps(metadata, ensure_ascii=False)),
    }
    async with httpx.AsyncClient(
        base_url=server_url.rstrip("/"),
        trust_env=False,
        timeout=timeout,
    ) as client:
        response = await client.post("/v1/voices", files=files)
        response.raise_for_status()
        if not response.content:
            return {}
        try:
            payload = response.json()
        except ValueError:
            return {}
    return payload if isinstance(payload, dict) else {}


async def collect_breeze_file(
    payload: dict[str, Any],
    voice_id: str,
    *,
    voices_dir: Path,
    timeout: float = 20.0,
) -> Path:
    """Wait for the server-written ``.breeze`` and return its path."""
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
    raise HarvestError(
        "breeze-server 已注册音色，但未找到对应的 .breeze 文件。"
        f"已尝试：{hint}。请确认 --voices-dir 与服务端 --voices-dir 一致。"
    )


# ---------------------------------------------------------------------------
# One skeleton pipeline
# ---------------------------------------------------------------------------
async def harvest_one(
    skeleton: dict[str, Any],
    *,
    args: argparse.Namespace,
    output_dir: Path,
    voices_dir: Path,
    server_url: str,
    ffmpeg_bin: str,
    pacer: RequestPacer,
    server_lock: asyncio.Lock,
) -> dict[str, Any]:
    """Synthesize, clean, register and export one skeleton."""
    voice_id = _text(skeleton.get("voice_id"))
    audio_post = _audio_post()
    retries = max(1, int(args.retries))

    with tempfile.TemporaryDirectory(prefix="breeze_neural_") as temp_dir:
        mp3_path = Path(temp_dir) / "edge.mp3"
        print(f"  [{voice_id}] 正在合成 edge-tts 参考音...", flush=True)
        await synthesize_edge_mp3(
            skeleton, mp3_path, pacer=pacer, retries=retries
        )

        sample_rate = audio_post.SAMPLE_RATE
        pcm = audio_post.decode_audio_to_pcm(
            mp3_path.read_bytes(), sample_rate, ffmpeg_bin
        )
        pcm = audio_post.preprocess_pcm_in_memory(pcm, sample_rate)
        if not pcm:
            raise QualityError("清洗后音频为空")
        duration_ms = audio_post.pcm_duration_ms(pcm, sample_rate)
        rms_dbfs = audio_post.measure_rms_dbfs(
            audio_post.trim_pcm_silence_for_measurement(pcm, sample_rate) or pcm
        )
        issues = check_sample_quality(duration_ms, rms_dbfs)
        if issues:
            raise QualityError("参考音未通过校验：" + "；".join(issues))

        wav_bytes = audio_post.pcm_to_wav_bytes(pcm, sample_rate)
        print(
            f"  [{voice_id}] 参考音 {duration_ms / 1000:.2f}s / "
            f"RMS {rms_dbfs:.1f} dBFS，正在注册 breeze-server...",
            flush=True,
        )
        # Registration must stay strictly serial: breeze-server writes into a
        # single voices directory and concurrent registrations can race.
        async with server_lock:
            payload = await register_voice_with_breeze_server(
                skeleton,
                wav_bytes,
                server_url=server_url,
                voice_id=voice_id,
                timeout=float(args.register_timeout),
            )
            breeze_path = await collect_breeze_file(
                payload, voice_id, voices_dir=voices_dir
            )
            breeze_bytes = breeze_path.read_bytes()
        if not breeze_bytes:
            raise HarvestError(f"breeze-server 产出为空：{breeze_path}")

        opus_bytes = audio_post.postprocess_pcm_to_opus(
            pcm,
            sample_rate=sample_rate,
            bitrate=args.bitrate,
            ffmpeg_bin=ffmpeg_bin,
        )
        opus_duration_ms = audio_post.ogg_opus_duration_ms(opus_bytes)
        if not isinstance(opus_duration_ms, int) or opus_duration_ms <= 0:
            opus_duration_ms = audio_post.opus_duration_ms(
                opus_bytes, sample_rate=sample_rate, ffmpeg_bin=ffmpeg_bin
            )
        opus_pcm = audio_post.decode_audio_to_pcm(
            opus_bytes, sample_rate, ffmpeg_bin
        )
        opus_rms = audio_post.measure_rms_dbfs(
            audio_post.trim_pcm_silence_for_measurement(opus_pcm, sample_rate)
            or opus_pcm
        )
        issues = check_sample_quality(opus_duration_ms, opus_rms)
        if issues:
            raise QualityError("Opus 样本未通过校验：" + "；".join(issues))

        base_cps = compute_base_cps(skeleton.get("sample_text", ""), opus_duration_ms)
        breeze_target = output_dir / "breeze" / f"{voice_id}.breeze"
        sample_target = output_dir / "samples" / f"{voice_id}.opus"
        _atomic_write_bytes(breeze_target, breeze_bytes)
        _atomic_write_bytes(sample_target, opus_bytes)

        return build_meta_entry(
            skeleton,
            duration_ms=opus_duration_ms,
            rms_dbfs=opus_rms,
            base_cps=base_cps,
            breeze_bytes=breeze_bytes,
            sample_bytes=opus_bytes,
            breeze_file=breeze_target.relative_to(output_dir).as_posix(),
            sample_file=sample_target.relative_to(output_dir).as_posix(),
        )


# ---------------------------------------------------------------------------
# CLI orchestration
# ---------------------------------------------------------------------------
def resolve_runtime(args: argparse.Namespace) -> tuple[Path, Path, str, str]:
    """Resolve output dir, voices dir, server URL and FFmpeg binary."""
    config = _load_config()
    output_dir = Path(args.output_dir).expanduser()

    if args.voices_dir:
        voices_dir = Path(args.voices_dir).expanduser()
    elif config is not None and hasattr(config, "resolved_voices_dir"):
        voices_dir = config.resolved_voices_dir()
    else:
        voices_dir = _REPO_ROOT / "voices"

    server_url = (
        _text(args.breeze_server_url)
        or _text(getattr(config, "breeze_server_url", ""))
        or DEFAULT_SERVER_URL
    )
    ffmpeg_bin = _text(args.ffmpeg_bin) or _text(
        getattr(config, "ffmpeg_bin", "")
    )
    return output_dir, Path(voices_dir), server_url, ffmpeg_bin


def run_dry(
    selected: Sequence[dict[str, Any]],
    *,
    all_entries: Sequence[dict[str, Any]],
    output_dir: Path,
) -> int:
    """Print the selected skeletons without touching the network or disk."""
    meta_by_id = _meta_by_id(read_meta(output_dir))
    print(f"=== 神经骨架转制清单（dry-run，共 {len(selected)} 个）===")
    print(
        f"{'序号':<4} {'voice_id':<30} {'edge_voice':<38} "
        f"{'音高':<7} {'动作'}"
    )
    for index, skeleton in enumerate(selected, 1):
        voice_id = _text(skeleton.get("voice_id"))
        skipped = is_complete(output_dir, skeleton, meta_by_id)
        action = "跳过（已产出）" if skipped else "待转制"
        print(
            f"{index:<4} {voice_id:<30} "
            f"{_text(skeleton.get('edge_voice')):<38} "
            f"{_text(skeleton.get('pitch')):<7} {action}"
        )
    pending = sum(
        1 for skeleton in selected
        if not is_complete(output_dir, skeleton, meta_by_id)
    )
    print(f"\n合计 {len(selected)} 个：待转制 {pending} 个，已产出跳过 "
          f"{len(selected) - pending} 个。dry-run 未发起任何网络请求。")
    try:
        import importlib.util

        has_edge_tts = importlib.util.find_spec("edge_tts") is not None
    except (ImportError, ValueError):
        has_edge_tts = False
    if not has_edge_tts:
        print(f"\n提示：当前环境未安装 edge-tts，实际转制前请运行 `{_INSTALL_HINT}`。")
    return 0


async def run_harvest(
    selected: Sequence[dict[str, Any]],
    *,
    all_entries: Sequence[dict[str, Any]],
    args: argparse.Namespace,
    output_dir: Path,
    voices_dir: Path,
    server_url: str,
    ffmpeg_bin: str,
) -> int:
    """Run the selected skeletons and maintain ``meta.json`` for resume."""
    for subdir in ("breeze", "samples"):
        (output_dir / subdir).mkdir(parents=True, exist_ok=True)
    ordered_ids = [_text(item.get("voice_id")) for item in all_entries]
    meta_by_id = _meta_by_id(read_meta(output_dir))

    pending: list[dict[str, Any]] = []
    for skeleton in selected:
        voice_id = _text(skeleton.get("voice_id"))
        if not args.force and is_complete(output_dir, skeleton, meta_by_id):
            print(f"跳过已产出：{voice_id}")
            continue
        pending.append(skeleton)

    if not pending:
        write_meta(output_dir, ordered_ids, meta_by_id)
        print("没有待转制条目，meta.json 已同步。")
        return 0

    # Fail fast with the install hint instead of repeating it per voice.
    try:
        load_edge_tts()
    except EdgeTTSUnavailable as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    pacer = RequestPacer()
    server_lock = asyncio.Lock()
    meta_lock = asyncio.Lock()
    semaphore = asyncio.Semaphore(max(1, min(2, int(args.concurrency))))
    failures: dict[str, str] = {}
    successes: list[str] = []

    async def worker(skeleton: dict[str, Any]) -> None:
        voice_id = _text(skeleton.get("voice_id"))
        async with semaphore:
            try:
                entry = await harvest_one(
                    skeleton,
                    args=args,
                    output_dir=output_dir,
                    voices_dir=voices_dir,
                    server_url=server_url,
                    ffmpeg_bin=ffmpeg_bin,
                    pacer=pacer,
                    server_lock=server_lock,
                )
            except Exception as exc:  # noqa: BLE001 - one voice must not stop the batch
                failures[voice_id] = str(exc) or exc.__class__.__name__
                print(f"  失败：{voice_id}：{failures[voice_id]}", file=sys.stderr)
                return
            async with meta_lock:
                meta_by_id[voice_id] = entry
                write_meta(output_dir, ordered_ids, meta_by_id)
            successes.append(voice_id)
            print(
                f"  完成：{voice_id}  base_cps={entry['base_cps']}  "
                f"时长={entry['duration_ms'] / 1000:.2f}s",
                flush=True,
            )

    print(
        f"开始转制 {len(pending)} 个神经骨架（并发 "
        f"{max(1, min(2, int(args.concurrency)))}，串行注册）..."
    )
    await asyncio.gather(*(worker(skeleton) for skeleton in pending))
    write_meta(output_dir, ordered_ids, meta_by_id)

    print(
        f"\n完成：成功 {len(successes)} 个，失败 {len(failures)} 个，"
        f"跳过 {len(selected) - len(pending)} 个。"
    )
    for voice_id, reason in failures.items():
        print(f"  - {voice_id}：{reason}", file=sys.stderr)
    return 1 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Harvest neutral edge-tts neural seeds into Breeze .breeze voices "
            "and 48 kHz Opus samples."
        )
    )
    parser.add_argument(
        "--skeletons",
        default=str(DEFAULT_SKELETONS_PATH),
        help=f"Neural skeleton JSON path (default: {DEFAULT_SKELETONS_PATH})",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Intermediate output directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--voices-dir",
        default=None,
        help="breeze-server voices directory (default: resolved_voices_dir() from config)",
    )
    parser.add_argument(
        "--breeze-server-url",
        default=None,
        help="Local breeze-server base URL (default: breeze_server_url from config)",
    )
    parser.add_argument(
        "--ffmpeg-bin",
        default=None,
        help="FFmpeg executable (default: ffmpeg_bin from config)",
    )
    parser.add_argument(
        "--only",
        default="",
        help="Comma separated voice_id / name / 1-based index selectors",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the selected skeletons without any network or disk writes",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-harvest entries that already have both artifacts",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Concurrent edge-tts synthesis workers, clamped to 1-2 (default: 1)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help=f"edge-tts attempts with exponential backoff (default: {DEFAULT_RETRIES})",
    )
    parser.add_argument(
        "--bitrate",
        default="48k",
        help="Opus sample bitrate (default: 48k)",
    )
    parser.add_argument(
        "--register-timeout",
        type=float,
        default=600.0,
        help="Seconds to wait for one breeze-server registration (default: 600)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        all_entries = load_skeletons(args.skeletons)
    except SkeletonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    try:
        selected = select_skeletons(all_entries, args.only)
    except ValueError as exc:
        parser.error(str(exc))

    output_dir, voices_dir, server_url, ffmpeg_bin = resolve_runtime(args)
    if args.dry_run:
        return run_dry(
            selected, all_entries=all_entries, output_dir=output_dir
        )

    try:
        return asyncio.run(
            run_harvest(
                selected,
                all_entries=all_entries,
                args=args,
                output_dir=output_dir,
                voices_dir=voices_dir,
                server_url=server_url,
                ffmpeg_bin=ffmpeg_bin,
            )
        )
    except KeyboardInterrupt:
        print("已中断，已产出的条目可直接断点续跑。", file=sys.stderr)
        return 130
    except HarvestError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
