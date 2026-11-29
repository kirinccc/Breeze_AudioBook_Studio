"""Audio postprocessing pipeline."""

from .audio_post import (
    OPUS_SAMPLE_RATE,
    SAMPLE_RATE,
    compute_clamped_gain_db,
    decode_audio_to_pcm,
    encode_pcm_to_mp3,
    generate_silence_opus,
    measure_rms_dbfs,
    pcm_to_wav_bytes,
    postprocess_pcm_to_opus,
    resolve_ffmpeg_bin,
    strip_wav_header_if_needed,
    trim_pcm_silence_for_measurement,
)

__all__ = [
    "OPUS_SAMPLE_RATE",
    "SAMPLE_RATE",
    "compute_clamped_gain_db",
    "decode_audio_to_pcm",
    "encode_pcm_to_mp3",
    "generate_silence_opus",
    "measure_rms_dbfs",
    "pcm_to_wav_bytes",
    "postprocess_pcm_to_opus",
    "resolve_ffmpeg_bin",
    "strip_wav_header_if_needed",
    "trim_pcm_silence_for_measurement",
]
