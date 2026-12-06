"""Offline acoustic quality-control helpers for harvested voice samples.

Only :mod:`numpy` is required; the optional ASR check imports ``faster_whisper``
and :mod:`app.pipeline.quality_gate` lazily.
"""

from __future__ import annotations

import importlib.util
import io
import math
import unicodedata
import wave

import numpy as np

FRAME_SEC, HOP_SEC = 0.04, 0.02
MIN_F0_HZ, MAX_F0_HZ = 55.0, 500.0
_MIN_RMS = 32768.0 * 10.0 ** (-45.0 / 20.0)
_BANDS, _DIM = 14, 30
_EDGES = np.geomspace(60.0, 8000.0, _BANDS + 1)
_F0_TABLE = {
    "M": {"elder": (68.0, 175.0), "youth": (82.0, 195.0), "adult": (72.0, 180.0), "middle": (72.0, 180.0)},
    "F": {"elder": (135.0, 310.0), "youth": (150.0, 350.0), "adult": (150.0, 350.0), "middle": (150.0, 350.0)},
}

def _samples(pcm: bytes) -> np.ndarray:
    raw = bytes(pcm or b"")
    usable = len(raw) - (len(raw) % 2)
    return np.frombuffer(raw[:usable], dtype="<i2").astype(np.float64) if usable > 0 else np.empty(0)

def _active_frames(pcm: bytes, rate: int) -> np.ndarray:
    samples = _samples(pcm)
    frame_len, hop = max(1, int(rate * FRAME_SEC)), max(1, int(rate * HOP_SEC))
    if samples.size < frame_len:
        return np.empty((0, frame_len), dtype=np.float64)
    frames = np.lib.stride_tricks.sliding_window_view(samples, frame_len)[::hop]
    frames = frames - frames.mean(axis=1, keepdims=True)
    return frames[np.sqrt(np.mean(frames * frames, axis=1)) >= _MIN_RMS]

def estimate_f0_median_hz(pcm: bytes, sample_rate: int = 24000) -> float:
    """Estimate median voiced F0 (Hz) with 40 ms / 20 ms autocorrelation."""
    rate = max(1, int(sample_rate))
    frames = _active_frames(pcm, rate)
    if frames.shape[0] == 0:
        return 0.0
    n = frames.shape[1]
    nfft = 1 << (2 * n - 1).bit_length()
    spec = np.fft.rfft(frames, n=nfft, axis=1)
    ac = np.fft.irfft(spec * np.conj(spec), n=nfft, axis=1)[:, :n]
    norm = np.divide(ac, ac[:, :1], out=np.zeros_like(ac), where=ac[:, :1] > 1e-12)
    lo, hi = max(1, int(rate / MAX_F0_HZ)), min(n - 1, int(rate / MIN_F0_HZ))
    values: list[float] = []
    for row in norm:
        seg = row[lo : hi + 1]
        if seg.size < 3 or float(seg.max()) < 0.3:
            continue
        local = np.where((seg[1:-1] >= seg[:-2]) & (seg[1:-1] >= seg[2:]) & (seg[1:-1] >= 0.85 * seg.max()))[0] + 1
        lag = int(local[0]) if local.size else int(np.argmax(seg))
        if MIN_F0_HZ <= rate / (lag + lo) <= MAX_F0_HZ:
            values.append(rate / (lag + lo))
    return float(np.median(values)) if values else 0.0

def expected_f0_range(gender: str, age: str) -> tuple[float, float] | None:
    """Return the expected F0 window for a gender/age pair (``None`` for U)."""
    g, a = str(gender or "").strip().upper(), str(age or "").strip().lower()
    if g not in {"M", "F"}:
        return None
    return (185.0, 430.0) if a == "child" else _F0_TABLE[g].get(a)

def check_gender_age_f0(f0_hz: float, gender: str, age: str) -> tuple[bool, str]:
    """Check an estimated F0 against the gender/age expectation."""
    if not f0_hz or f0_hz <= 0:
        return False, "未检测到有效基频"
    window = expected_f0_range(gender, age)
    if window is None or window[0] <= f0_hz <= window[1]:
        return True, ""
    low, high = window
    return False, f"F0 {f0_hz:.1f}Hz 超出 {str(gender).upper()}/{str(age).lower()} 期望区间 {low:.0f}-{high:.0f}Hz"

def compute_voice_fingerprint(pcm: bytes, sample_rate: int = 24000) -> list[float]:
    """Return a 30-D L2-normalised spectral/F0 fingerprint (zeros if silent)."""
    rate = max(1, int(sample_rate))
    frames = _active_frames(pcm, rate)
    if frames.shape[0] < 3:
        return [0.0] * _DIM
    n = frames.shape[1]
    power = np.abs(np.fft.rfft(frames * np.hanning(n), axis=1)) ** 2
    freqs = np.fft.rfftfreq(n, 1.0 / rate)
    band_cols = []
    for low, high in zip(_EDGES[:-1], _EDGES[1:]):
        mask = (freqs >= low) & (freqs < high)
        db = 10.0 * np.log10(power[:, mask if mask.any() else np.ones_like(freqs, dtype=bool)].mean(axis=1) + 1e-12)
        band_cols.append(db)
    band_matrix = np.stack(band_cols, axis=1)  # (num_frames, 14)
    # Center each frame across frequency bands (loudness-independent spectral envelope)
    band_matrix = band_matrix - band_matrix.mean(axis=1, keepdims=True)
    means = [float(v) for v in band_matrix.mean(axis=0)]
    stds = [float(v) for v in band_matrix.std(axis=0)]
    f0 = estimate_f0_median_hz(pcm, rate)
    f0_features = [min(f0 / 50.0, 12.0), math.log2(max(f0, 50.0) / 100.0) * 6.0] if f0 > 0 else [0.0, 0.0]
    vector = np.asarray([*means, *stds, *f0_features])
    norm = float(np.linalg.norm(vector))
    return [float(v) for v in vector / norm] if np.isfinite(norm) and norm > 0 else [0.0] * _DIM

def find_duplicate_pairs(fingerprints: dict[str, list[float]], genders: dict[str, str], threshold: float = 0.96) -> list[dict]:
    """Return same-gender fingerprint pairs at or above ``threshold``."""
    usable: dict[str, np.ndarray] = {}
    for voice_id, values in (fingerprints or {}).items():
        vector = np.asarray(values or [], dtype=np.float64)
        norm = float(np.linalg.norm(vector))
        if vector.size and np.any(vector) and norm > 0:
            usable[voice_id] = vector / norm
    pairs: list[dict] = []
    ids = list(usable)
    for index, left in enumerate(ids):
        for right in ids[index + 1 :]:
            if str(genders.get(left, "")).upper() != str(genders.get(right, "")).upper():
                continue
            similarity = float(np.dot(usable[left], usable[right]))
            if similarity >= threshold:
                pairs.append({"a": left, "b": right, "similarity": round(similarity, 6)})
    pairs.sort(key=lambda item: (-item["similarity"], item["a"], item["b"]))
    return pairs

def _pcm_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1); writer.setsampwidth(2)
        writer.setframerate(int(sample_rate)); writer.writeframes(bytes(pcm or b""))
    return buffer.getvalue()

_ASR_MODELS: dict[str, object] = {}


def _wav_bytes_to_16k_float(wav_bytes: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
        rate = reader.getframerate()
        raw = reader.readframes(reader.getnframes())
    audio = np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
    if rate == 16000 or audio.size == 0:
        return audio
    target_len = max(1, int(round(audio.size * 16000.0 / float(rate))))
    x_old = np.linspace(0.0, 1.0, audio.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, target_len, endpoint=False)
    return np.interp(x_new, x_old, audio).astype(np.float32)


def run_optional_asr_cer(wav_bytes: bytes, expected_text: str, *, model: str = "tiny", max_cer: float = 0.15) -> dict:
    """Run the optional faster-whisper CER check, degrading gracefully."""
    result: dict = {"skipped": False, "ok": True, "cer": None, "transcript": "", "error": ""}
    try:
        if importlib.util.find_spec("faster_whisper") is None:
            return {**result, "skipped": True}
        from app.pipeline import quality_gate  # noqa: PLC0415 - lazy optional
        from faster_whisper import WhisperModel  # noqa: PLC0415 - lazy optional

        whisper = _ASR_MODELS.get(model)
        if whisper is None:
            whisper = WhisperModel(model, device="cpu", compute_type="int8")
            _ASR_MODELS[model] = whisper
        audio_16k = _wav_bytes_to_16k_float(wav_bytes)
        segments, _info = whisper.transcribe(audio_16k, language="zh", beam_size=1, vad_filter=False, initial_prompt="以下是普通话简体中文句子。")
        transcript = "".join(seg.text for seg in segments).strip()
        cer = float(quality_gate.compute_cer(expected_text, transcript))
    except Exception as exc:  # noqa: BLE001 - optional CPU ASR never blocks QC
        return {**result, "skipped": True, "error": str(exc)}
    result.update({"cer": cer, "transcript": transcript, "ok": cer <= float(max_cer)})
    return result

def _effective_chars(text: str) -> int:
    return sum(1 for char in str(text or "") if not char.isspace() and not unicodedata.category(char).startswith("P"))

def evaluate_voice_pcm(
    pcm: bytes, expected_text: str, *, gender: str, age: str, sample_rate: int = 24000,
    run_asr: bool = False, asr_model: str = "tiny", max_cer: float = 0.15,
) -> dict:
    """Run the acoustic/F0/optional-ASR gate on one mono s16 PCM take."""
    rate = max(1, int(sample_rate))
    samples = _samples(pcm)
    duration_ms = int(samples.size * 1000 / rate)
    rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0
    rms_dbfs = 20.0 * math.log10(min(rms / 32768.0, 1.0)) if rms > 0 else -120.0
    clipping_ratio = float(np.mean(np.abs(samples) >= 32700.0)) if samples.size else 0.0
    chars = _effective_chars(expected_text)
    cps = round(chars / (duration_ms / 1000.0), 2) if duration_ms > 0 else 0.0
    f0_hz = estimate_f0_median_hz(pcm, rate)
    fingerprint = compute_voice_fingerprint(pcm, rate)

    errors: list[str] = []
    warnings: list[str] = []
    if samples.size == 0 or duration_ms <= 0:
        errors.append("音频为空")
    else:
        if not 3500 <= duration_ms <= 13000: errors.append(f"时长 {duration_ms / 1000:.2f}s 超出 3.5-13.0s")
        elif not 3800 <= duration_ms <= 12700: warnings.append("时长接近边界")
        if chars:
            if not 2.5 <= cps <= 6.5: errors.append(f"语速 {cps:.2f} CPS 超出 2.5-6.5")
            elif not 2.7 <= cps <= 6.3: warnings.append("语速接近边界")
        if not -34.0 <= rms_dbfs <= -8.0: errors.append(f"RMS {rms_dbfs:.1f} dBFS 超出 -34--8")
        elif not -32.0 <= rms_dbfs <= -10.0: warnings.append("RMS 接近边界")
        if clipping_ratio >= 0.005: errors.append(f"削波率 {clipping_ratio:.3f} 过高")
        ok, reason = check_gender_age_f0(f0_hz, gender, age)
        if not ok: errors.append(reason)

    cer: float | None = None
    transcript = ""
    if run_asr and samples.size:
        asr = run_optional_asr_cer(_pcm_to_wav(pcm, rate), expected_text, model=asr_model, max_cer=max_cer)
        if not asr["skipped"]:
            cer, transcript = asr["cer"], asr["transcript"]
            if not asr["ok"]: errors.append(f"ASR CER {cer:.2f} 超过 {max_cer}")
        elif asr.get("error"):
            warnings.append(f"ASR 跳过: {asr['error']}")

    status = "fail" if errors else ("borderline" if warnings else "pass")
    return {
        "status": status, "f0_hz": round(f0_hz, 2), "cps": cps, "duration_ms": duration_ms,
        "rms_dbfs": round(rms_dbfs, 2), "clipping_ratio": round(clipping_ratio, 4),
        "cer": cer, "transcript": transcript, "fingerprint": fingerprint,
        "warnings": warnings, "errors": errors,
    }
