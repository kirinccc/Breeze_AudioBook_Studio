"""Quality gates for generated speech segments (Stage 2 + optional ASR)."""

from __future__ import annotations

import os
import re
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Callable

from .splitter import OFFICIAL_VOCAL_TAGS

_MIN_SHORT_DURATION_SEC = 0.15
_MAX_SHORT_DURATION_SEC = 3.5
_MIN_CPS = 2.0
_MAX_CPS = 7.5
_SHORT_MEDIUM_CHARS = 12
_MAX_SHORT_MEDIUM_CPS = 9.2
_TAG_BONUS_SEC = 0.6

# -- selective ASR sampling thresholds --------------------------------------
_SELECTIVE_LONG_CHARS = 60
_SELECTIVE_MIN_CPS = 2.5
_SELECTIVE_MAX_CPS = 6.5
_SELECTIVE_DIGITS_RE = re.compile(r"\d{2,}")
_SELECTIVE_LATIN_RE = re.compile(r"[A-Za-z]{2,}")
_SELECTIVE_MAX_PUNCTUATION = 6

# ``faster_whisper`` models are expensive to load, so keep one per
# (model, device, compute type, cpu threads) combination.
_WHISPER_MODELS: dict[tuple[str, str, str, int], Any] = {}

_PREVIEW_CHARS = 24


def count_effective_chars(tts_text: str) -> tuple[int, int]:
    """Count speakable characters and official vocal tags in ``tts_text``.

    Official tags (``[笑]``, ``[叹气]``, ``[咳嗽]``, ``[清嗓子]``) are removed
    and counted separately.  Whitespace and punctuation do not contribute to
    the effective character count.
    """
    if not tts_text:
        return 0, 0
    text = str(tts_text)
    tag_count = 0
    for tag in OFFICIAL_VOCAL_TAGS:
        tag_count += text.count(tag)
        text = text.replace(tag, "")

    effective = 0
    for char in text:
        if char.isspace():
            continue
        if unicodedata.category(char).startswith("P"):
            continue
        effective += 1
    return effective, tag_count


def evaluate_speech_speed(
    tts_text: str, duration_ms: int
) -> tuple[str, str]:
    """Evaluate speech speed and return ``(quality_flag, quality_note)``.

    Short utterances (fewer than six effective characters) are judged by
    absolute duration because CPS is too noisy for them.  Longer utterances
    must fall within ``[2.0, 7.5]`` characters per second after subtracting
    the extra breathing time implied by official vocal tags.
    """
    if duration_ms is None or duration_ms <= 0:
        return "failed", "empty_audio"

    duration_sec = float(duration_ms) / 1000.0
    effective_chars, tag_count = count_effective_chars(tts_text)
    tag_bonus_sec = tag_count * _TAG_BONUS_SEC

    if effective_chars < 6:
        if _MIN_SHORT_DURATION_SEC <= duration_sec <= _MAX_SHORT_DURATION_SEC + tag_bonus_sec:
            return "ok", ""
        if duration_sec < _MIN_SHORT_DURATION_SEC:
            return (
                "warn_speed",
                f"short_too_fast duration={duration_sec:.2f}s chars={effective_chars}",
            )
        return (
            "warn_speed",
            f"short_too_slow duration={duration_sec:.2f}s chars={effective_chars}",
        )

    speech_sec = max(0.15, duration_sec - tag_bonus_sec)
    cps = effective_chars / speech_sec
    max_cps = (
        _MAX_SHORT_MEDIUM_CPS
        if effective_chars <= _SHORT_MEDIUM_CHARS
        else _MAX_CPS
    )
    if _MIN_CPS <= cps <= max_cps:
        return "ok", ""
    direction = "slow" if cps < _MIN_CPS else "fast"
    return (
        "warn_speed",
        f"{direction} cps={cps:.2f} chars={effective_chars} speech={speech_sec:.2f}s",
    )


# ---------------------------------------------------------------------------
# Optional ASR cross-check (Stage 3)
# ---------------------------------------------------------------------------
def normalize_asr_text(text: str) -> str:
    """Strip official vocal tags, whitespace and punctuation for CER."""
    if not text:
        return ""
    normalized = str(text)
    for tag in OFFICIAL_VOCAL_TAGS:
        normalized = normalized.replace(tag, "")
    return "".join(
        char
        for char in normalized
        if not char.isspace()
        and not unicodedata.category(char).startswith("P")
    )


def _levenshtein(left: str, right: str) -> int:
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)

    previous = list(range(len(right) + 1))
    for row, left_char in enumerate(left, start=1):
        current = [row]
        for column, right_char in enumerate(right, start=1):
            cost = 0 if left_char == right_char else 1
            current.append(
                min(
                    previous[column] + 1,
                    current[column - 1] + 1,
                    previous[column - 1] + cost,
                )
            )
        previous = current
    return previous[-1]


def compute_cer(expected_text: str, actual_text: str) -> float:
    """Return the character error rate of ``actual_text`` vs the script."""
    expected_norm = normalize_asr_text(expected_text)
    if not expected_norm:
        return 0.0
    actual_norm = normalize_asr_text(actual_text)
    distance = _levenshtein(expected_norm, actual_norm)
    return distance / max(1, len(expected_norm))


def _preview(text: str, limit: int = _PREVIEW_CHARS) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "…"


def should_run_asr_check(
    mode: str,
    tts_text: str,
    duration_ms: int,
    quality_flag: str = "ok",
) -> bool:
    """Decide whether a segment needs the optional CPU ASR cross-check.

    ``"off"`` never samples, ``"all"`` always does, and ``"selective"`` only
    samples segments where ASR is likely to catch a real problem: long text,
    speech rate near the acceptance edges, digits/Latin words, or unusually
    dense punctuation.  Segments already flagged by the speed gate are left
    to the retry loop.
    """
    if quality_flag != "ok":
        return False
    normalized = str(mode or "").strip().lower()
    if normalized == "all":
        return True
    if normalized != "selective":
        return False

    effective_chars, tag_count = count_effective_chars(tts_text)
    if effective_chars > _SELECTIVE_LONG_CHARS:
        return True

    if effective_chars >= 6 and duration_ms and duration_ms > 0:
        speech_sec = max(
            0.15, duration_ms / 1000.0 - tag_count * _TAG_BONUS_SEC
        )
        cps = effective_chars / speech_sec
        if cps < _SELECTIVE_MIN_CPS or cps > _SELECTIVE_MAX_CPS:
            return True

    text = str(tts_text or "")
    for tag in OFFICIAL_VOCAL_TAGS:
        text = text.replace(tag, "")
    if _SELECTIVE_DIGITS_RE.search(text) or _SELECTIVE_LATIN_RE.search(text):
        return True
    punctuation = sum(
        1 for char in text if unicodedata.category(char).startswith("P")
    )
    return punctuation >= _SELECTIVE_MAX_PUNCTUATION


def _load_whisper_model(
    model_name: str,
    device: str = "cpu",
    compute_type: str = "int8",
    cpu_threads: int = 4,
) -> Any:
    key = str(model_name or "tiny")
    dev = str(device or "cpu")
    ctype = str(compute_type or "int8")
    try:
        threads = max(1, int(cpu_threads))
    except (TypeError, ValueError):
        threads = 4
    cache_key = (key, dev, ctype, threads)
    cached = _WHISPER_MODELS.get(cache_key)
    if cached is None:
        # Accept entries cached by older 3-tuple keyed code paths.
        cached = _WHISPER_MODELS.get((key, dev, ctype))
    if cached is not None:
        return cached
    from faster_whisper import WhisperModel

    model = WhisperModel(
        key,
        device=dev,
        compute_type=ctype,
        cpu_threads=threads,
    )
    _WHISPER_MODELS[cache_key] = model
    return model


def _run_whisper(model: Any, source: str) -> str:
    result = model.transcribe(source)
    segments = result[0] if isinstance(result, tuple) else result
    if segments is None:
        return ""
    parts: list[str] = []
    for segment in segments:
        text = getattr(segment, "text", None)
        if text is None and isinstance(segment, str):
            text = segment
        if text:
            parts.append(str(text))
    return "".join(parts)


def _transcribe_audio(
    audio_data: bytes | Path | str,
    model_name: str,
    ffmpeg_bin: str,
    *,
    device: str = "cpu",
    compute_type: str = "int8",
) -> str:
    # ``faster_whisper`` decodes through PyAV; ``ffmpeg_bin`` is accepted for
    # API symmetry with the rest of the pipeline.
    del ffmpeg_bin
    model = _load_whisper_model(
        model_name,
        device=device,
        compute_type=compute_type,
        cpu_threads=4,
    )
    if isinstance(audio_data, (bytes, bytearray)):
        fd, temp_name = tempfile.mkstemp(prefix="breeze_asr_", suffix=".opus")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(bytes(audio_data))
            return _run_whisper(model, temp_name)
        finally:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    return _run_whisper(model, str(audio_data))


def transcribe_wav_bytes(
    wav_bytes: bytes,
    *,
    model_name: str = "tiny",
    device: str = "cpu",
    compute_type: str = "int8",
    cpu_threads: int = 4,
) -> str:
    """Transcribe WAV bytes through the shared faster-whisper model cache.

    ``ImportError``/``ModuleNotFoundError`` propagate so HTTP callers can
    report the missing optional dependency.
    """
    model = _load_whisper_model(
        model_name,
        device=device,
        compute_type=compute_type,
        cpu_threads=cpu_threads,
    )
    fd, temp_name = tempfile.mkstemp(prefix="breeze_inspect_", suffix=".wav")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(bytes(wav_bytes))
        return _run_whisper(model, temp_name)
    finally:
        try:
            os.unlink(temp_name)
        except OSError:
            pass


def evaluate_asr_quality(
    audio_data: bytes | Path | str,
    expected_text: str,
    *,
    enabled: bool = False,
    model_name: str = "tiny",
    max_cer: float = 0.25,
    transcriber: Callable[[Any], str] | None = None,
    ffmpeg_bin: str = "",
    device: str = "cpu",
    compute_type: str = "int8",
    mode: str | None = None,
    duration_ms: int | None = None,
) -> tuple[str, str]:
    """Cross-check synthesized audio against ``expected_text`` with ASR.

    Returns ``(quality_flag, quality_note)``.  Any missing dependency or
    transcription failure degrades to ``("ok", "")`` so a slow/optional ASR
    check never blocks the main synthesis flow.  When ``mode`` is provided it
    decides whether to run (``"off"`` / ``"selective"`` / ``"all"``);
    otherwise the legacy ``enabled`` boolean is used unchanged.
    """
    if mode is not None:
        if not should_run_asr_check(
            mode, expected_text, duration_ms or 0, quality_flag="ok"
        ):
            return "ok", ""
    elif not enabled:
        return "ok", ""
    # Tiny utterances stay unreliable for CER and were always skipped.
    if count_effective_chars(expected_text)[0] < 8:
        return "ok", ""

    try:
        if transcriber is not None:
            transcript = transcriber(audio_data)
        else:
            transcript = _transcribe_audio(
                audio_data,
                model_name,
                ffmpeg_bin,
                device=device,
                compute_type=compute_type,
            )
    except Exception:
        return "ok", ""

    transcript = "" if transcript is None else str(transcript)
    cer = compute_cer(expected_text, transcript)
    if cer > max_cer:
        return (
            "warn_asr",
            f"cer={cer:.2f} expected={_preview(expected_text)} "
            f"actual={_preview(transcript)}",
        )
    return "ok", ""


__all__ = [
    "compute_cer",
    "count_effective_chars",
    "evaluate_asr_quality",
    "evaluate_speech_speed",
    "normalize_asr_text",
    "should_run_asr_check",
    "transcribe_wav_bytes",
]
