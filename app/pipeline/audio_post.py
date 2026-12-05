"""PCM postprocessing helpers built on FFmpeg.

The upstream breeze-server returns raw 16-bit mono PCM at 24 kHz.  Android's
Inkpaper client expects Ogg/Opus (48 kHz) or MP3.  Edge silence and short fades
are handled in memory on 10 ms blocks (no gain is ever applied there), while
FFmpeg only applies a *clamped* loudness gain (so whispers stay quieter than
shouts), limits peaks, and resamples to 48 kHz.
"""

from __future__ import annotations

import io
import math
import operator
import shutil
import struct
import subprocess
import sys
import wave
from array import array
from pathlib import Path
from typing import Any

SAMPLE_RATE = 24000
OPUS_SAMPLE_RATE = 48000

# ``level=0`` disables the limiter's automatic makeup gain: whispers must stay
# quieter than shouts after postprocessing.
_LIMITERS = (
    "alimiter=limit=-1.5dB:attack=5:release=50:level=0",
    "alimiter=limit=-1.5dB:attack=5:release=50",
)


def resolve_ffmpeg_bin(configured: str = "") -> str:
    """Resolve an FFmpeg executable from config, PATH, or imageio-ffmpeg."""
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(configured)
        if found:
            return found

    found = shutil.which("ffmpeg")
    if found:
        return found

    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return str(exe)
    except Exception:  # pragma: no cover - depends on optional install
        pass

    raise RuntimeError(
        "FFmpeg was not found. Install ffmpeg, set ffmpeg_bin in config.yaml, "
        "or install the imageio-ffmpeg package."
    )


def strip_wav_header_if_needed(
    raw: bytes, default_sample_rate: int = SAMPLE_RATE
) -> tuple[bytes, int]:
    """Return ``(pcm_frames, sample_rate)`` for WAV input, or raw PCM as-is."""
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(raw), "rb") as reader:
                sample_rate = reader.getframerate()
                frames = reader.readframes(reader.getnframes())
        except (wave.Error, EOFError):
            return raw, default_sample_rate
        return frames, sample_rate or default_sample_rate
    return raw, default_sample_rate


def pcm_to_wav_bytes(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw mono s16 PCM in a minimal WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm)
    return buffer.getvalue()


def ogg_opus_duration_ms(audio_bytes: bytes) -> int | None:
    """Return the exact duration of Ogg/Opus bytes in ms, or ``None``.

    Only Ogg page headers and the ``OpusHead`` pre-skip are inspected, so no
    FFmpeg decode subprocess is needed.  Invalid or truncated page structures
    (including non-Ogg payloads) yield ``None`` so callers can fall back.
    """
    data = bytes(audio_bytes or b"")
    pos = 0
    pre_skip: int | None = None
    last_granule: int | None = None
    while len(data) >= pos + 27:
        if data[pos : pos + 4] != b"OggS":
            return None
        granule_position = struct.unpack_from("<q", data, pos + 6)[0]
        page_segments = data[pos + 26]
        table_start = pos + 27
        table_end = table_start + page_segments
        if table_end > len(data):
            return None
        segment_table = data[table_start:table_end]
        body_end = table_end + sum(segment_table)
        if body_end > len(data):
            return None
        if pre_skip is None:
            packet = data[table_end:body_end]
            if not packet.startswith(b"OpusHead") or len(packet) < 12:
                return None
            pre_skip = struct.unpack_from("<H", packet, 10)[0]
        if granule_position >= 0:
            last_granule = granule_position
        pos = body_end
    if pre_skip is None or last_granule is None:
        return None
    samples = max(0, last_granule - pre_skip)
    return int(samples * 1000 / OPUS_SAMPLE_RATE)


def opus_duration_ms(
    audio_bytes: bytes, sample_rate: int = SAMPLE_RATE, ffmpeg_bin: str = ""
) -> int:
    """Return Opus duration in ms, parsing Ogg headers before decoding via FFmpeg."""
    parsed = ogg_opus_duration_ms(audio_bytes)
    if isinstance(parsed, int):
        return parsed
    decoded = decode_audio_to_pcm(audio_bytes, sample_rate, ffmpeg_bin)
    return int(len(decoded) / (sample_rate * 2) * 1000)


def _pcm_samples(pcm: bytes) -> array:
    usable = len(pcm) - (len(pcm) % 2)
    samples = array("h")
    if usable:
        samples.frombytes(pcm[:usable])
        if sys.byteorder != "little":  # pragma: no cover - big-endian hosts
            samples.byteswap()
    return samples


def _samples_to_pcm(samples: array) -> bytes:
    """Serialise ``array("h")`` back to little-endian s16 bytes."""
    if sys.byteorder != "little":  # pragma: no cover - big-endian hosts
        samples = array("h", samples)
        samples.byteswap()
    return samples.tobytes()


def pcm_duration_ms(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> int:
    """Return the duration of raw mono s16le PCM in whole milliseconds."""
    return int((len(pcm) // 2) * 1000 / max(1, int(sample_rate)))


def preprocess_pcm_in_memory(
    pcm: bytes,
    sample_rate: int = SAMPLE_RATE,
    *,
    threshold_db: float = -45.0,
    min_active_ms: int = 20,
    pad_start_ms: int = 20,
    pad_end_ms: int = 35,
    fade_ms: int = 8,
) -> bytes:
    """Trim edge silence and fade head/tail of raw s16le PCM in memory.

    FFmpeg's ``silenceremove``/``areverse``/``afade`` chain costs several full
    audio passes; scanning 10 ms blocks here is much cheaper.  Only attenuation
    fades are applied, so the result can never clip.
    """
    if not pcm or len(pcm) < 2:
        return pcm
    total_samples = len(pcm) // 2
    if total_samples <= 0:
        return pcm

    rate = max(1, int(sample_rate))
    block_samples = max(1, int(rate * 10 / 1000))
    min_active_blocks = max(1, math.ceil(min_active_ms / 10))
    threshold_amplitude = 32768.0 * (10.0 ** (threshold_db / 20.0))
    threshold_square = threshold_amplitude * threshold_amplitude
    samples = _pcm_samples(pcm)
    block_count = (total_samples + block_samples - 1) // block_samples

    def block_is_active(index: int) -> bool:
        begin = index * block_samples
        block = samples[begin : begin + block_samples]
        if not block:
            return False
        mean_square = sum(map(operator.mul, block, block)) / len(block)
        return mean_square > threshold_square

    first_sample: int | None = None
    run = 0
    run_start = 0
    for index in range(block_count):
        if block_is_active(index):
            if run == 0:
                run_start = index
            run += 1
            if run >= min_active_blocks:
                first_sample = run_start * block_samples
                break
        else:
            run = 0
    if first_sample is None:
        return pcm

    last_sample: int | None = None
    run = 0
    run_end = total_samples
    for index in range(block_count - 1, -1, -1):
        if block_is_active(index):
            if run == 0:
                run_end = (index + 1) * block_samples
            run += 1
            if run >= min_active_blocks:
                last_sample = min(run_end, total_samples)
                break
        else:
            run = 0
    if last_sample is None:  # pragma: no cover - forward scan already matched
        last_sample = total_samples

    start = max(0, first_sample - int(rate * pad_start_ms / 1000))
    end = min(total_samples, last_sample + int(rate * pad_end_ms / 1000))
    if end <= start:
        return pcm

    start_byte = start * 2
    end_byte = end * 2
    length_samples = end - start
    fade_samples = min(int(rate * fade_ms / 1000), length_samples // 2)
    if fade_samples <= 0:
        return pcm[start_byte:end_byte]

    head = _pcm_samples(pcm[start_byte : start_byte + fade_samples * 2])
    tail = _pcm_samples(pcm[end_byte - fade_samples * 2 : end_byte])
    if len(head) != fade_samples or len(tail) != fade_samples:
        return pcm[start_byte:end_byte]  # pragma: no cover - defensive
    for index in range(fade_samples):
        gain = index / fade_samples
        head[index] = int(head[index] * gain)
        reverse_index = fade_samples - 1 - index
        tail[reverse_index] = int(tail[reverse_index] * gain)

    trimmed = bytearray(pcm[start_byte:end_byte])
    trimmed[: fade_samples * 2] = _samples_to_pcm(head)
    trimmed[-fade_samples * 2 :] = _samples_to_pcm(tail)
    return bytes(trimmed)


def measure_rms_dbfs(pcm: bytes) -> float:
    """Measure RMS level of raw s16 PCM in dBFS (pure Python)."""
    samples = _pcm_samples(pcm)
    if not samples:
        return -120.0
    total = float(sum(map(operator.mul, samples, samples)))
    rms = math.sqrt(total / len(samples))
    if rms <= 1e-9:
        return -120.0
    return 20.0 * math.log10(min(rms / 32768.0, 1.0))


def trim_pcm_silence_for_measurement(
    pcm: bytes,
    sample_rate: int = SAMPLE_RATE,
    threshold_db: float = -45.0,
) -> bytes:
    """Trim leading/trailing near-silence so loudness is measured on speech."""
    del sample_rate  # amplitude threshold; rate kept for API parity
    samples = _pcm_samples(pcm)
    if not samples:
        return b""
    threshold = 32768.0 * (10.0 ** (threshold_db / 20.0))
    start = 0
    end = len(samples)
    while start < end and abs(samples[start]) <= threshold:
        start += 1
    while end > start and abs(samples[end - 1]) <= threshold:
        end -= 1
    if start >= end:
        return b""
    return samples[start:end].tobytes()


def compute_clamped_gain_db(
    pcm: bytes,
    sample_rate: int = SAMPLE_RATE,
    target_dbfs: float = -18.0,
    min_db: float = -6.0,
    max_db: float = 6.0,
) -> float:
    """Compute a gain that nudges speech toward ``target_dbfs`` within bounds."""
    if min_db > max_db:
        min_db, max_db = max_db, min_db
    trimmed = trim_pcm_silence_for_measurement(pcm, sample_rate)
    measured = measure_rms_dbfs(trimmed if trimmed else pcm)
    gain = target_dbfs - measured
    return float(min(max(gain, min_db), max_db))


def _run_ffmpeg(
    cmd: list[str], payload: bytes, timeout: float = 180.0
) -> subprocess.CompletedProcess[bytes]:
    kwargs: dict[str, object] = {
        "input": payload,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "timeout": timeout,
        "check": False,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, **kwargs)  # type: ignore[call-overload]


def _filter_chain(gain_db: float, limiter: str, tempo: float = 1.0) -> str:
    if abs(tempo - 1.0) >= 0.01:
        clamped = min(max(float(tempo), 0.85), 1.25)
        # ``atempo`` must precede the limiter: after tempo-stretching the
        # limiter sees the final peak level, so no overshoot escapes.
        return (
            f"volume={gain_db:.2f}dB,atempo={clamped:.4f},"
            f"{limiter},aresample={OPUS_SAMPLE_RATE}"
        )
    return f"volume={gain_db:.2f}dB,{limiter},aresample={OPUS_SAMPLE_RATE}"


def _filter_candidates(gain_db: float, tempo: float = 1.0) -> list[str]:
    """Ordered filter chains: preferred first, then compatibility fallbacks."""
    return [_filter_chain(gain_db, limiter, tempo) for limiter in _LIMITERS]


def _encode_ogg_opus(
    pcm: bytes,
    sample_rate: int,
    bitrate: str,
    ffmpeg_bin: str,
    filter_chain: str,
    compression_level: int = 5,
) -> bytes:
    base = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "s16le",
        "-ar",
        str(sample_rate),
        "-ac",
        "1",
        "-i",
        "pipe:0",
        "-af",
        filter_chain,
        "-b:a",
        bitrate,
        "-ar",
        str(OPUS_SAMPLE_RATE),
        "-ac",
        "1",
    ]
    level = max(0, min(10, int(compression_level)))
    encoder_options = (
        [
            "-c:a",
            "libopus",
            "-vbr",
            "on",
            "-application",
            "audio",
            "-compression_level",
            str(level),
        ],
        ["-c:a", "opus", "-strict", "-2"],
    )
    last_error = ""
    for options in encoder_options:
        cmd = base + options + ["-f", "ogg", "pipe:1"]
        try:
            result = _run_ffmpeg(cmd, pcm)
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_error = str(exc)
            continue
        if result.returncode == 0 and result.stdout:
            return result.stdout
        last_error = result.stderr.decode("utf-8", "replace")
    raise RuntimeError(f"FFmpeg Opus encoding failed: {last_error.strip()[:500]}")


def _encode_mp3(pcm: bytes, sample_rate: int, bitrate: str, ffmpeg_bin: str, filter_chain: str) -> bytes:
    base = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "s16le",
        "-ar",
        str(sample_rate),
        "-ac",
        "1",
        "-i",
        "pipe:0",
        "-af",
        filter_chain,
        "-b:a",
        bitrate,
        "-ar",
        str(OPUS_SAMPLE_RATE),
        "-ac",
        "1",
        "-c:a",
        "libmp3lame",
        "-f",
        "mp3",
        "pipe:1",
    ]
    try:
        result = _run_ffmpeg(base, pcm)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"FFmpeg MP3 encoding failed: {exc}") from exc
    if result.returncode != 0 or not result.stdout:
        message = result.stderr.decode("utf-8", "replace")
        raise RuntimeError(f"FFmpeg MP3 encoding failed: {message.strip()[:500]}")
    return result.stdout


def postprocess_pcm_to_opus(
    pcm: bytes,
    sample_rate: int = SAMPLE_RATE,
    bitrate: str = "40k",
    ffmpeg_bin: str = "",
    compression_level: int = 5,
    *,
    already_preprocessed: bool = False,
    tempo: float = 1.0,
) -> bytes:
    """Preprocess, balance, limit, resample, and encode PCM as Ogg/Opus."""
    if not pcm:
        raise ValueError("Cannot postprocess empty PCM data")
    audio, rate = strip_wav_header_if_needed(pcm, sample_rate)
    if not audio:
        raise ValueError("PCM payload contains no audio frames")
    if not already_preprocessed:
        audio = preprocess_pcm_in_memory(audio, rate)
    ffmpeg = resolve_ffmpeg_bin(ffmpeg_bin)
    gain_db = compute_clamped_gain_db(audio, rate)

    last_error: Exception | None = None
    for chain in _filter_candidates(gain_db, tempo=tempo):
        try:
            return _encode_ogg_opus(
                audio,
                rate,
                bitrate,
                ffmpeg,
                chain,
                compression_level=compression_level,
            )
        except RuntimeError as exc:
            last_error = exc
    raise RuntimeError(f"Unable to encode Ogg/Opus: {last_error}")


def encode_pcm_to_mp3(
    pcm: bytes,
    sample_rate: int = SAMPLE_RATE,
    bitrate: str = "96k",
    ffmpeg_bin: str = "",
    tempo: float = 1.0,
) -> bytes:
    """Apply the same safe loudness chain and encode mono MP3."""
    if not pcm:
        raise ValueError("Cannot encode empty PCM data")
    audio, rate = strip_wav_header_if_needed(pcm, sample_rate)
    if not audio:
        raise ValueError("PCM payload contains no audio frames")
    audio = preprocess_pcm_in_memory(audio, rate)
    ffmpeg = resolve_ffmpeg_bin(ffmpeg_bin)
    gain_db = compute_clamped_gain_db(audio, rate)

    last_error: Exception | None = None
    for chain in _filter_candidates(gain_db, tempo=tempo):
        try:
            return _encode_mp3(audio, rate, bitrate, ffmpeg, chain)
        except RuntimeError as exc:
            last_error = exc
    raise RuntimeError(f"Unable to encode MP3: {last_error}")


def generate_silence_opus(
    duration_ms: int,
    bitrate: str = "24k",
    ffmpeg_bin: str = "",
) -> bytes:
    """Generate silent 48 kHz mono Ogg/Opus audio of ``duration_ms`` milliseconds."""
    if duration_ms <= 0:
        raise ValueError("duration_ms must be positive")
    ffmpeg = resolve_ffmpeg_bin(ffmpeg_bin)
    seconds = max(duration_ms, 1) / 1000.0
    base = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=mono",
        "-t",
        f"{seconds:.4f}",
        "-b:a",
        bitrate,
        "-ar",
        str(OPUS_SAMPLE_RATE),
        "-ac",
        "1",
    ]
    encoder_options = (
        ["-c:a", "libopus", "-vbr", "on", "-application", "audio"],
        ["-c:a", "opus", "-strict", "-2"],
    )
    last_error = ""
    for options in encoder_options:
        cmd = base + options + ["-f", "ogg", "pipe:1"]
        try:
            result = _run_ffmpeg(cmd, b"", timeout=60.0)
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_error = str(exc)
            continue
        if result.returncode == 0 and result.stdout:
            return result.stdout
        last_error = result.stderr.decode("utf-8", "replace")
    raise RuntimeError(f"FFmpeg silence generation failed: {last_error.strip()[:500]}")


def transcode_and_trim_to_wav(
    audio_bytes: bytes,
    *,
    start_sec: float | None = None,
    end_sec: float | None = None,
    target_sample_rate: int = SAMPLE_RATE,
    ffmpeg_bin: str = "",
) -> tuple[bytes, float, float]:
    """Decode arbitrary audio/video to 24 kHz WAV and optionally trim it.

    Returns ``(wav_bytes, original_duration_sec, trimmed_duration_sec)``.
    """
    if not audio_bytes:
        raise ValueError("Cannot transcode empty audio data")
    try:
        rate = max(1, int(target_sample_rate))
    except (TypeError, ValueError) as exc:
        raise ValueError("target_sample_rate must be a positive integer") from exc

    try:
        pcm = decode_audio_to_pcm(
            audio_bytes, sample_rate=rate, ffmpeg_bin=ffmpeg_bin
        )
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - FFmpeg decoding failure
        raise ValueError(f"Unable to decode audio: {exc}") from exc
    if not pcm:
        raise ValueError("Decoded audio contains no samples")

    total_samples = len(pcm) // 2
    original_duration_sec = total_samples / rate

    start = 0.0
    end = float(total_samples) / rate
    try:
        if start_sec is not None:
            start = float(start_sec)
        if end_sec is not None:
            end = float(end_sec)
    except (TypeError, ValueError) as exc:
        raise ValueError("start_sec and end_sec must be numbers") from exc
    if start < 0:
        raise ValueError("start_sec must be >= 0")
    if end <= start:
        raise ValueError("end_sec must be greater than start_sec")

    # Snap to frame boundaries; never exceed the decoded audio length.
    start_sample = min(total_samples, max(0, int(round(start * rate))))
    end_sample = min(total_samples, max(0, int(round(end * rate))))
    if end_sample <= start_sample:
        raise ValueError("Trimmed audio is empty")

    trimmed_pcm = pcm[start_sample * 2 : end_sample * 2]
    if not trimmed_pcm:
        raise ValueError("Trimmed audio is empty")
    trimmed_duration_sec = len(trimmed_pcm) / (2 * rate)
    return (
        pcm_to_wav_bytes(trimmed_pcm, rate),
        round(original_duration_sec, 3),
        round(trimmed_duration_sec, 3),
    )


def inspect_reference_audio(wav_bytes: bytes) -> dict[str, Any]:
    """Measure a reference WAV and return a clone-readiness report.

    Parsing is pure Python (``wave``/``struct``); no FFmpeg dependency.
    """
    if not wav_bytes:
        raise ValueError("Cannot inspect empty audio data")
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
            channels = reader.getnchannels()
            sample_rate = reader.getframerate()
            sample_width = reader.getsampwidth()
            frames = reader.readframes(reader.getnframes())
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"Unable to parse WAV audio: {exc}") from exc
    if sample_width != 2:
        raise ValueError("Only 16-bit PCM WAV audio is supported")
    if not frames or channels <= 0 or sample_rate <= 0:
        raise ValueError("WAV audio contains no samples")

    samples = _pcm_samples(frames)
    if not samples:
        raise ValueError("WAV audio contains no samples")

    total_samples = len(samples)
    duration_sec = total_samples / (sample_rate * channels)
    peak = max(abs(sample) for sample in samples)
    mean_square = sum(map(operator.mul, samples, samples)) / total_samples
    rms = math.sqrt(mean_square)

    def _db(value: float) -> float:
        if value <= 0:
            return -120.0
        return 20.0 * math.log10(min(value / 32768.0, 1.0))

    rms_db = _db(rms)
    peak_db = _db(float(peak))
    clipping_ratio = sum(1 for sample in samples if abs(sample) >= 32700) / total_samples

    window_samples = max(1, int(sample_rate * 0.02)) * channels
    silent_windows = 0
    window_count = 0
    threshold = 32768.0 * (10.0 ** (-45.0 / 20.0))
    for begin in range(0, total_samples, window_samples):
        block = samples[begin : begin + window_samples]
        if not block:
            continue
        window_count += 1
        block_rms = math.sqrt(
            sum(map(operator.mul, block, block)) / len(block)
        )
        if block_rms < threshold:
            silent_windows += 1
    silence_ratio = silent_windows / window_count if window_count else 1.0

    issues: list[str] = []
    bad = False
    warn = False
    if duration_sec < 3:
        issues.append("duration_below_3s")
        bad = True
    elif duration_sec < 5:
        issues.append("duration_below_5s")
        warn = True
    if duration_sec > 20:
        issues.append("duration_above_20s")
        warn = True
    if clipping_ratio > 0.01:
        issues.append("severe_clipping")
        bad = True
    elif clipping_ratio > 0.002:
        issues.append("mild_clipping")
        warn = True
    if rms_db < -38.0:
        issues.append("loudness_too_low")
        bad = True
    if silence_ratio > 0.55:
        issues.append("silence_ratio_high")
        warn = True

    verdict = "bad" if bad else ("warn" if warn else "good")
    return {
        "sampleRate": int(sample_rate),
        "channels": int(channels),
        "rmsDb": round(rms_db, 2),
        "peakDb": round(peak_db, 2),
        "clippingRatio": round(clipping_ratio, 4),
        "silenceRatio": round(silence_ratio, 4),
        "verdict": verdict,
        "issues": issues,
    }


def encode_pcm_to_format(
    pcm: bytes,
    *,
    fmt: str = "opus",
    sample_rate: int = SAMPLE_RATE,
    ffmpeg_bin: str = "",
    tempo: float = 1.0,
) -> tuple[bytes, str]:
    """Encode raw mono s16 PCM to ``opus`` (Ogg), ``mp3`` or ``wav``."""
    normalized = str(fmt or "").strip().lower()
    if normalized not in {"opus", "mp3", "wav"}:
        raise ValueError(f"Unsupported audio format: {fmt!r}")
    if not pcm:
        raise ValueError("Cannot encode empty PCM data")

    if normalized == "opus":
        return (
            postprocess_pcm_to_opus(
                pcm, sample_rate, ffmpeg_bin=ffmpeg_bin, tempo=tempo
            ),
            "audio/ogg",
        )
    if normalized == "mp3":
        return (
            encode_pcm_to_mp3(pcm, sample_rate, ffmpeg_bin=ffmpeg_bin, tempo=tempo),
            "audio/mpeg",
        )

    audio, _rate = strip_wav_header_if_needed(pcm, sample_rate)
    if not audio:
        raise ValueError("PCM payload contains no audio frames")
    return pcm_to_wav_bytes(audio, sample_rate), "audio/wav"


def concatenate_pcm_with_pauses(
    segments: list[tuple[bytes, int]], sample_rate: int = SAMPLE_RATE
) -> bytes:
    """Join ``(pcm, pause_after_ms)`` segments with exact silent frame counts."""
    try:
        rate = max(1, int(sample_rate))
    except (TypeError, ValueError) as exc:
        raise ValueError("sample_rate must be a positive integer") from exc

    chunks: list[bytes] = []
    for pcm, pause_after_ms in segments:
        data = bytes(pcm or b"")
        if len(data) % 2:
            data = data[:-1]
        chunks.append(data)
        try:
            pause_ms = float(pause_after_ms or 0)
        except (TypeError, ValueError):
            pause_ms = 0.0
        frames = max(0, int(rate * pause_ms / 1000.0))
        if frames:
            chunks.append(b"\x00\x00" * frames)
    return b"".join(chunks)


def decode_audio_to_pcm(
    audio_bytes: bytes,
    sample_rate: int = SAMPLE_RATE,
    ffmpeg_bin: str = "",
) -> bytes:
    """Decode any FFmpeg-readable audio to mono s16 PCM (verification helper)."""
    if not audio_bytes:
        raise ValueError("Cannot decode empty audio data")
    ffmpeg = resolve_ffmpeg_bin(ffmpeg_bin)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        "pipe:0",
        "-vn",
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "pipe:1",
    ]
    result = _run_ffmpeg(cmd, audio_bytes)
    if result.returncode != 0 or not result.stdout:
        message = result.stderr.decode("utf-8", "replace")
        raise RuntimeError(f"FFmpeg decoding failed: {message.strip()[:500]}")
    return result.stdout


__all__ = [
    "OPUS_SAMPLE_RATE",
    "SAMPLE_RATE",
    "compute_clamped_gain_db",
    "concatenate_pcm_with_pauses",
    "decode_audio_to_pcm",
    "encode_pcm_to_format",
    "encode_pcm_to_mp3",
    "generate_silence_opus",
    "inspect_reference_audio",
    "measure_rms_dbfs",
    "ogg_opus_duration_ms",
    "opus_duration_ms",
    "pcm_duration_ms",
    "pcm_to_wav_bytes",
    "postprocess_pcm_to_opus",
    "preprocess_pcm_in_memory",
    "resolve_ffmpeg_bin",
    "strip_wav_header_if_needed",
    "transcode_and_trim_to_wav",
    "trim_pcm_silence_for_measurement",
]
