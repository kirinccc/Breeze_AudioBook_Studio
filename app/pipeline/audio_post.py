"""PCM postprocessing helpers built on FFmpeg.

The upstream breeze-server returns raw 16-bit mono PCM at 24 kHz.  Android's
Inkpaper client expects Ogg/Opus (48 kHz) or MP3.  The chain below trims edge
silence, applies a *clamped* loudness gain (so whispers stay quieter than
shouts), limits peaks, adds short fades, and resamples to 48 kHz.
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

SAMPLE_RATE = 24000
OPUS_SAMPLE_RATE = 48000

_SILENCE_FRONT = (
    "silenceremove=start_periods=1:start_duration=0.02:"
    "start_threshold=-45dB:start_silence=0.03"
)
_SILENCE_BACK = (
    "silenceremove=start_periods=1:start_duration=0.02:"
    "start_threshold=-45dB:start_silence=0.05"
)
# ``level=0`` disables the limiter's automatic makeup gain: whispers must stay
# quieter than shouts after postprocessing.
_LIMITERS = (
    "alimiter=limit=-1.5dB:attack=5:release=50:level=0",
    "alimiter=limit=-1.5dB:attack=5:release=50",
)
_FADE_IN = "afade=t=in:st=0:d=0.008"
_FADE_OUT = "areverse,afade=t=in:st=0:d=0.008,areverse"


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
    return subprocess.run(
        cmd,
        input=payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def _filter_chain(gain_db: float, trim_silence: bool, limiter: str) -> str:
    parts: list[str] = []
    if trim_silence:
        parts.extend([_SILENCE_FRONT, "areverse", _SILENCE_BACK, "areverse"])
    parts.extend(
        [
            f"volume={gain_db:.2f}dB",
            limiter,
            _FADE_IN,
            _FADE_OUT,
            f"aresample={OPUS_SAMPLE_RATE}",
        ]
    )
    return ",".join(parts)


def _filter_candidates(gain_db: float) -> list[str]:
    """Ordered filter chains: preferred first, then compatibility fallbacks."""
    chains: list[str] = []
    for limiter in _LIMITERS:
        for trim in (True, False):
            chains.append(_filter_chain(gain_db, trim, limiter))
    return chains


def _encode_ogg_opus(
    pcm: bytes, sample_rate: int, bitrate: str, ffmpeg_bin: str, filter_chain: str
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
    encoder_options = (
        ["-c:a", "libopus", "-vbr", "on", "-application", "audio"],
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
) -> bytes:
    """Trim, balance, limit, fade, resample, and encode PCM as Ogg/Opus."""
    if not pcm:
        raise ValueError("Cannot postprocess empty PCM data")
    audio, rate = strip_wav_header_if_needed(pcm, sample_rate)
    if not audio:
        raise ValueError("PCM payload contains no audio frames")
    ffmpeg = resolve_ffmpeg_bin(ffmpeg_bin)
    gain_db = compute_clamped_gain_db(audio, rate)

    last_error: Exception | None = None
    for chain in _filter_candidates(gain_db):
        try:
            return _encode_ogg_opus(audio, rate, bitrate, ffmpeg, chain)
        except RuntimeError as exc:
            last_error = exc
    raise RuntimeError(f"Unable to encode Ogg/Opus: {last_error}")


def encode_pcm_to_mp3(
    pcm: bytes,
    sample_rate: int = SAMPLE_RATE,
    bitrate: str = "96k",
    ffmpeg_bin: str = "",
) -> bytes:
    """Apply the same safe loudness chain and encode mono MP3."""
    if not pcm:
        raise ValueError("Cannot encode empty PCM data")
    audio, rate = strip_wav_header_if_needed(pcm, sample_rate)
    if not audio:
        raise ValueError("PCM payload contains no audio frames")
    ffmpeg = resolve_ffmpeg_bin(ffmpeg_bin)
    gain_db = compute_clamped_gain_db(audio, rate)

    last_error: Exception | None = None
    for chain in _filter_candidates(gain_db):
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
    "decode_audio_to_pcm",
    "encode_pcm_to_mp3",
    "generate_silence_opus",
    "measure_rms_dbfs",
    "ogg_opus_duration_ms",
    "opus_duration_ms",
    "pcm_to_wav_bytes",
    "postprocess_pcm_to_opus",
    "resolve_ffmpeg_bin",
    "strip_wav_header_if_needed",
    "trim_pcm_silence_for_measurement",
]
