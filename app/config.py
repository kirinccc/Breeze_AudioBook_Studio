"""Studio configuration loading with YAML + environment overrides."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

import yaml

CONFIG_ENV_VAR = "BREEZE_STUDIO_CONFIG"

_PACKAGE_DIR = Path(__file__).resolve().parent
BASE_DIR = _PACKAGE_DIR.parent


def default_config_path() -> Path:
    """Config path used when ``BREEZE_STUDIO_CONFIG`` is not set."""
    return BASE_DIR / "config.yaml"


@dataclass
class StudioConfig:
    """Runtime configuration for the studio bridge service."""

    host: str = "0.0.0.0"
    port: int = 8081
    breeze_server_url: str = "http://127.0.0.1:8080"
    studio_token: str = ""
    voices_dir: str = ""
    seed_wavs_dir: str = ""
    ffmpeg_bin: str = ""
    opus_bitrate: str = "40k"
    mp3_bitrate: str = "96k"
    default_dialogue_cfg: float = 2.5
    default_design_cfg: float = 3.5

    # -- Stage 2 offline pack pipeline ----------------------------------
    data_dir: str = ""
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_sec: float = 75.0
    llm_max_retries: int = 1
    max_segment_chars: int = 150
    chapter_title_announce: bool = True
    max_quality_retries: int = 3
    tts_parallel_slots: int = 1

    # -- Tier 2 pipeline tuning -----------------------------------------
    narration_cfg_gating: bool = True
    filter_neutral_emotions: bool = True
    opus_compression_level: int = 5
    director_prefetch_chapters: int = 1
    segment_flush_interval: int = 5

    # -- Stage 3 ASR quality check --------------------------------------
    # ``asr_check_mode`` is the authoritative switch ("off" | "selective" |
    # "all"); ``asr_check_enabled`` is the legacy boolean, still honoured for
    # callers that build the dataclass directly.
    asr_check_mode: str = "off"
    asr_check_enabled: bool = False
    asr_check_model: str = "tiny"
    asr_check_max_cer: float = 0.25
    asr_check_device: str = "cpu"
    asr_check_compute_type: str = "int8"

    # -- Stage 4 multi-engine TTS ---------------------------------------
    tts_provider: str = "breeze-cpp"
    compat_tts_base_url: str = ""
    compat_tts_api_key: str = ""
    compat_tts_model: str = "tts-1"
    compat_tts_format: str = "wav"

    # -- path helpers ---------------------------------------------------
    def resolved_voices_dir(self) -> Path:
        """Voices directory, defaulting to ``<project>/voices``."""
        return Path(self.voices_dir).expanduser() if self.voices_dir else BASE_DIR / "voices"

    def resolved_seed_wavs_dir(self) -> Path:
        """Preview/reference WAV directory, defaulting to ``<project>/seed_wavs``."""
        return (
            Path(self.seed_wavs_dir).expanduser()
            if self.seed_wavs_dir
            else BASE_DIR / "seed_wavs"
        )

    def resolved_data_dir(self, root: Path | None = None) -> Path:
        """Pack/database directory, defaulting to ``<root>/data``."""
        if self.data_dir:
            return Path(self.data_dir).expanduser()
        return (Path(root) if root is not None else BASE_DIR) / "data"

    def resolved_asr_check_mode(self) -> str:
        """Normalised ASR check mode, honouring the legacy ``enabled`` flag."""
        mode = str(self.asr_check_mode or "").strip().lower()
        if mode in {"selective", "all"}:
            return mode
        if self.asr_check_enabled:
            return "all"
        return "off"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    # -- loading --------------------------------------------------------
    @classmethod
    def from_mapping(cls, values: Mapping[str, Any] | None) -> "StudioConfig":
        """Build a config from a mapping, ignoring unknown keys."""
        cfg = cls()
        if not values:
            return cfg
        known = {field.name for field in fields(cls)}
        normalized: dict[str, Any] = {}
        nested = values.get("asr_check")
        if isinstance(nested, Mapping):
            for source, target in (
                ("mode", "asr_check_mode"),
                ("enabled", "asr_check_enabled"),
                ("model", "asr_check_model"),
                ("max_cer", "asr_check_max_cer"),
                ("device", "asr_check_device"),
                ("compute_type", "asr_check_compute_type"),
            ):
                if nested.get(source) is not None:
                    normalized[target] = nested[source]
        for key, value in values.items():
            if key == "asr_check" or key not in known or value is None:
                continue
            # Flat keys win over the nested block when both are present.
            normalized[key] = value
        for key, value in normalized.items():
            setattr(cfg, key, _coerce(key, value))
        # Legacy ``enabled: true`` without an explicit mode means "check all".
        raw_mode = normalized.get("asr_check_mode")
        if cfg.asr_check_enabled and (
            raw_mode is None or not str(raw_mode).strip()
        ):
            cfg.asr_check_mode = "all"
        return cfg


_INT_DEFAULTS = {
    "port": 8081,
    "max_segment_chars": 150,
    "max_quality_retries": 3,
    "tts_parallel_slots": 1,
    "llm_max_retries": 1,
    "opus_compression_level": 5,
    "director_prefetch_chapters": 1,
    "segment_flush_interval": 5,
}
_FLOAT_DEFAULTS = {
    "default_dialogue_cfg": 2.5,
    "default_design_cfg": 3.5,
    "asr_check_max_cer": 0.25,
    "llm_timeout_sec": 75.0,
}
_TRUE_TEXT = {"1", "true", "yes", "on", "y"}


def _coerce(key: str, value: Any) -> Any:
    if key in _INT_DEFAULTS:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = _INT_DEFAULTS[key]
        if key == "tts_parallel_slots":
            return max(1, parsed)
        if key == "llm_max_retries":
            return max(0, parsed)
        if key == "opus_compression_level":
            return max(0, min(10, parsed))
        if key == "director_prefetch_chapters":
            return max(0, min(3, parsed))
        if key == "segment_flush_interval":
            return max(1, parsed)
        return parsed
    if key in _FLOAT_DEFAULTS:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return _FLOAT_DEFAULTS[key]
        if key == "llm_timeout_sec":
            return parsed if parsed > 0 else _FLOAT_DEFAULTS[key]
        return parsed
    if key in {
        "chapter_title_announce",
        "asr_check_enabled",
        "narration_cfg_gating",
        "filter_neutral_emotions",
    }:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in _TRUE_TEXT
    if key == "asr_check_mode":
        mode = str(value or "").strip().lower()
        return mode if mode in {"off", "selective", "all"} else "off"
    if key == "asr_check_device":
        return str(value).strip() or "cpu"
    if key == "asr_check_compute_type":
        return str(value).strip().lower() or "int8"
    return str(value)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return raw if isinstance(raw, dict) else {}


def load_config(config_path: str | Path | None = None) -> StudioConfig:
    """Load configuration from YAML plus environment overrides.

    Resolution order: explicit ``config_path`` -> ``BREEZE_STUDIO_CONFIG`` ->
    ``tools/breeze-studio/config.yaml`` -> built-in defaults.
    """
    if config_path is not None:
        path = Path(config_path).expanduser()
    elif os.environ.get(CONFIG_ENV_VAR):
        path = Path(os.environ[CONFIG_ENV_VAR]).expanduser()
    else:
        path = default_config_path()

    config = StudioConfig.from_mapping(_load_yaml(path))
    _apply_env_overrides(config)
    return config


def _apply_env_overrides(config: StudioConfig) -> None:
    mapping = {
        "BREEZE_SERVER_URL": "breeze_server_url",
        "BREEZE_STUDIO_TOKEN": "studio_token",
        "BREEZE_VOICES_DIR": "voices_dir",
        "BREEZE_SEED_WAVS_DIR": "seed_wavs_dir",
        "BREEZE_FFMPEG_BIN": "ffmpeg_bin",
        "BREEZE_STUDIO_HOST": "host",
        "BREEZE_STUDIO_PORT": "port",
        "BREEZE_DATA_DIR": "data_dir",
        "BREEZE_LLM_BASE_URL": "llm_base_url",
        "BREEZE_LLM_API_KEY": "llm_api_key",
        "BREEZE_LLM_MODEL": "llm_model",
        "BREEZE_LLM_TIMEOUT_SEC": "llm_timeout_sec",
        "BREEZE_LLM_MAX_RETRIES": "llm_max_retries",
        "BREEZE_MAX_SEGMENT_CHARS": "max_segment_chars",
        "BREEZE_CHAPTER_TITLE_ANNOUNCE": "chapter_title_announce",
        "BREEZE_MAX_QUALITY_RETRIES": "max_quality_retries",
        "BREEZE_TTS_PARALLEL_SLOTS": "tts_parallel_slots",
        "BREEZE_NARRATION_CFG_GATING": "narration_cfg_gating",
        "BREEZE_FILTER_NEUTRAL_EMOTIONS": "filter_neutral_emotions",
        "BREEZE_OPUS_COMPRESSION_LEVEL": "opus_compression_level",
        "BREEZE_DIRECTOR_PREFETCH_CHAPTERS": "director_prefetch_chapters",
        "BREEZE_SEGMENT_FLUSH_INTERVAL": "segment_flush_interval",
        "BREEZE_ASR_CHECK_MODE": "asr_check_mode",
        "BREEZE_ASR_CHECK_ENABLED": "asr_check_enabled",
        "BREEZE_ASR_CHECK_MODEL": "asr_check_model",
        "BREEZE_ASR_CHECK_MAX_CER": "asr_check_max_cer",
        "BREEZE_ASR_CHECK_DEVICE": "asr_check_device",
        "BREEZE_ASR_CHECK_COMPUTE_TYPE": "asr_check_compute_type",
        "BREEZE_TTS_PROVIDER": "tts_provider",
        "BREEZE_COMPAT_TTS_BASE_URL": "compat_tts_base_url",
        "BREEZE_COMPAT_TTS_API_KEY": "compat_tts_api_key",
        "BREEZE_COMPAT_TTS_MODEL": "compat_tts_model",
        "BREEZE_COMPAT_TTS_FORMAT": "compat_tts_format",
    }
    for env_name, field_name in mapping.items():
        value = os.environ.get(env_name)
        if value is None:
            continue
        setattr(config, field_name, _coerce(field_name, value))


__all__ = [
    "BASE_DIR",
    "CONFIG_ENV_VAR",
    "StudioConfig",
    "default_config_path",
    "load_config",
]
