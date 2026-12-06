"""Studio configuration loading with YAML + environment overrides."""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

CONFIG_ENV_VAR = "BREEZE_STUDIO_CONFIG"

_PACKAGE_DIR = Path(__file__).resolve().parent
BASE_DIR = _PACKAGE_DIR.parent

SECRET_FIELDS = ("llm_api_key", "studio_token", "compat_tts_api_key")
APP_RESTART_FIELDS = frozenset(
    {
        "host",
        "port",
        "data_dir",
        "tts_provider",
        "breeze_server_url",
        "compat_tts_base_url",
        "compat_tts_api_key",
        "compat_tts_model",
        "compat_tts_format",
    }
)
ENGINE_RESTART_FIELDS = frozenset(
    {
        "breeze_server_bin",
        "breeze_model_path",
        "breeze_ws_port",
        "voices_dir",
        "tts_parallel_slots",
    }
)


def _is_frozen(frozen: bool | None = None) -> bool:
    return bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)


def _executable_dir(executable_path: Path | str | None = None) -> Path:
    if executable_path is not None:
        candidate = Path(executable_path).expanduser()
        # Accept a directory as well as the executable path itself.
        if candidate.is_dir():
            return candidate.resolve()
        return candidate.resolve().parent
    executable = getattr(sys, "executable", None)
    return Path(executable).resolve().parent if executable else Path.cwd()


def resolve_frontend_dist_dir() -> Path:
    """Bundled frontend assets directory (PyInstaller vs. source checkout)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "frontend" / "dist"
    return BASE_DIR / "frontend" / "dist"


def resolve_workspace_dir(
    config_path: Path | str | None = None,
    *,
    frozen: bool | None = None,
    executable_path: Path | str | None = None,
) -> Path:
    """Resolve the writable workspace directory for the current mode."""
    if config_path is not None:
        return Path(config_path).expanduser().resolve().parent
    env_path = os.environ.get(CONFIG_ENV_VAR)
    if env_path:
        return Path(env_path).expanduser().resolve().parent
    if not _is_frozen(frozen):
        return BASE_DIR
    exe_dir = _executable_dir(executable_path)
    if (exe_dir / "portable.flag").exists():
        return exe_dir / "workspace"
    local_appdata = os.environ.get("LOCALAPPDATA")
    base = Path(local_appdata) if local_appdata else Path.home()
    return base / "InkPaperStudio"


def default_config_path() -> Path:
    """Config path used when ``BREEZE_STUDIO_CONFIG`` is not set."""
    return resolve_workspace_dir() / "config.yaml"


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
    export_dir: str = ""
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

    # -- V3 tempo / pacing / expressive dialogue tuning -----------------
    output_tempo: float = 1.08
    pause_scale: float = 0.85
    mild_dialogue_cfg: float = 1.7
    enable_mild_emotions: bool = True
    casting_funnel_threshold: int = 40

    # -- Voice Registry (online catalog & auto-sync) --------------------
    voice_registry_urls: list[str] = field(default_factory=list)
    auto_download_registry_voices: bool = True
    auto_restart_engine_on_voice_install: bool = True
    registry_cache_ttl_sec: int = 3600
    registry_fallback_min_local_score: int = 20
    registry_fallback_score_margin: int = 12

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

    # -- Desktop shell (Windows) ----------------------------------------
    breeze_server_bin: str = ""
    breeze_model_path: str = ""
    breeze_ws_port: int = 8090
    auto_start_engine: bool = True
    minimize_to_tray: bool = True
    theme: str = "system"

    # -- path helpers ---------------------------------------------------
    def resolved_voices_dir(self) -> Path:
        """Voices directory, defaulting to ``<workspace>/voices``."""
        return (
            Path(self.voices_dir).expanduser()
            if self.voices_dir
            else resolve_workspace_dir() / "voices"
        )

    def resolved_seed_wavs_dir(self) -> Path:
        """Preview/reference WAV directory, defaulting to ``<workspace>/seed_wavs``."""
        return (
            Path(self.seed_wavs_dir).expanduser()
            if self.seed_wavs_dir
            else resolve_workspace_dir() / "seed_wavs"
        )

    def resolved_data_dir(self, root: Path | None = None) -> Path:
        """Pack/database directory, defaulting to ``<root>/data``."""
        if self.data_dir:
            return Path(self.data_dir).expanduser()
        base = Path(root) if root is not None else resolve_workspace_dir()
        return base / "data"

    def resolved_export_dir(self, data_dir: Path | None = None) -> Path:
        """Export output directory, defaulting to ``<data_dir>/exports``."""
        if self.export_dir:
            return Path(self.export_dir).expanduser()
        base = Path(data_dir) if data_dir is not None else self.resolved_data_dir()
        return base / "exports"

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


def save_config(config: StudioConfig, path: Path | str | None = None) -> Path:
    """Persist ``config`` to YAML using an atomic same-directory replace."""
    if path is not None:
        target = Path(path).expanduser()
    elif os.environ.get(CONFIG_ENV_VAR):
        target = Path(os.environ[CONFIG_ENV_VAR]).expanduser()
    else:
        target = default_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = yaml.safe_dump(
        config.as_dict(), allow_unicode=True, sort_keys=False
    )
    fd, tmp_name = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return target


def mask_secret(value: str) -> str:
    """Return a display-safe representation of a secret value."""
    text = str(value or "")
    if not text.strip():
        return ""
    if len(text) <= 4:
        return "****"
    if len(text) <= 8:
        return text[:2] + "****"
    return text[:3] + "****" + text[-4:]


def masked_config_dict(config: StudioConfig) -> dict[str, Any]:
    """Config mapping safe for UI/API exposure (secrets replaced)."""
    data = config.as_dict()
    for field in SECRET_FIELDS:
        value = data.pop(field, "")
        data[f"has_{field}"] = bool(value)
        data[f"{field}_masked"] = mask_secret(value)
    return data


def classify_config_changes(
    old: StudioConfig, new: StudioConfig
) -> dict[str, bool]:
    """Classify a config change by which component must restart."""
    old_values = old.as_dict()
    new_values = new.as_dict()
    return {
        "needs_engine_restart": any(
            old_values.get(field) != new_values.get(field)
            for field in ENGINE_RESTART_FIELDS
        ),
        "needs_app_restart": any(
            old_values.get(field) != new_values.get(field)
            for field in APP_RESTART_FIELDS
        ),
    }


def apply_config_update(
    current: StudioConfig, patch: Mapping[str, Any]
) -> tuple[StudioConfig, dict[str, bool]]:
    """Apply a UI patch, preserving unchanged/masked secrets."""
    merged = current.as_dict()
    known = {field.name for field in fields(StudioConfig)}
    for key, value in patch.items():
        if key in known and value is not None:
            merged[key] = value
    for field in SECRET_FIELDS:
        incoming = patch.get(field)
        existing = getattr(current, field)
        if patch.get(f"clear_{field}"):
            merged[field] = ""
        elif (
            field not in patch
            or incoming is None
            or incoming == ""
            or incoming == mask_secret(existing)
        ):
            merged[field] = existing
        else:
            merged[field] = str(incoming).strip()
    new_config = StudioConfig.from_mapping(merged)
    return new_config, classify_config_changes(current, new_config)


_INT_DEFAULTS = {
    "port": 8081,
    "max_segment_chars": 150,
    "max_quality_retries": 3,
    "tts_parallel_slots": 1,
    "llm_max_retries": 1,
    "opus_compression_level": 5,
    "director_prefetch_chapters": 1,
    "segment_flush_interval": 5,
    "breeze_ws_port": 8090,
    "casting_funnel_threshold": 40,
    "registry_cache_ttl_sec": 3600,
    "registry_fallback_min_local_score": 20,
    "registry_fallback_score_margin": 12,
}
_FLOAT_DEFAULTS = {
    "default_dialogue_cfg": 2.5,
    "default_design_cfg": 3.5,
    "asr_check_max_cer": 0.25,
    "llm_timeout_sec": 75.0,
    "output_tempo": 1.08,
    "pause_scale": 0.85,
    "mild_dialogue_cfg": 1.7,
}
_TRUE_TEXT = {"1", "true", "yes", "on", "y"}


def _parse_registry_urls(value: Any) -> list[str]:
    """Normalise ``voice_registry_urls`` to a clean, ordered, unique list."""
    if isinstance(value, str):
        items: list[Any] = value.replace(",", "\n").splitlines()
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        urls.append(text)
    return urls


def _coerce(key: str, value: Any) -> Any:
    if key == "voice_registry_urls":
        return _parse_registry_urls(value)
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
        if key == "breeze_ws_port":
            return max(1, min(65535, parsed))
        if key == "casting_funnel_threshold":
            return max(1, parsed)
        return parsed
    if key in _FLOAT_DEFAULTS:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return _FLOAT_DEFAULTS[key]
        if key == "llm_timeout_sec":
            return parsed if parsed > 0 else _FLOAT_DEFAULTS[key]
        if key == "output_tempo":
            return min(max(parsed, 0.85), 1.25)
        if key == "pause_scale":
            return min(max(parsed, 0.50), 1.50)
        if key == "mild_dialogue_cfg":
            return min(max(parsed, 1.2), 2.2)
        return parsed
    if key in {
        "chapter_title_announce",
        "enable_mild_emotions",
        "asr_check_enabled",
        "narration_cfg_gating",
        "filter_neutral_emotions",
        "auto_start_engine",
        "minimize_to_tray",
        "auto_download_registry_voices",
        "auto_restart_engine_on_voice_install",
    }:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in _TRUE_TEXT
    if key == "asr_check_mode":
        mode = str(value or "").strip().lower()
        return mode if mode in {"off", "selective", "all"} else "off"
    if key == "theme":
        theme = str(value or "").strip().lower()
        return theme if theme in {"paper", "ink-night", "system"} else "system"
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
        "BREEZE_OUTPUT_TEMPO": "output_tempo",
        "BREEZE_PAUSE_SCALE": "pause_scale",
        "BREEZE_MILD_DIALOGUE_CFG": "mild_dialogue_cfg",
        "BREEZE_ENABLE_MILD_EMOTIONS": "enable_mild_emotions",
        "BREEZE_CASTING_FUNNEL_THRESHOLD": "casting_funnel_threshold",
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
    "APP_RESTART_FIELDS",
    "BASE_DIR",
    "CONFIG_ENV_VAR",
    "ENGINE_RESTART_FIELDS",
    "SECRET_FIELDS",
    "StudioConfig",
    "apply_config_update",
    "classify_config_changes",
    "default_config_path",
    "load_config",
    "mask_secret",
    "masked_config_dict",
    "resolve_frontend_dist_dir",
    "resolve_workspace_dir",
    "save_config",
]
