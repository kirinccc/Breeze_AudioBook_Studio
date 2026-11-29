"""Pluggable TTS providers."""

from .base import TtsProvider
from .breeze_cpp import (
    OFFICIAL_VOCAL_TAGS,
    BreezeCppProvider,
    RealtimePriorityGate,
    select_cfg_scale,
)
from .openai_compat import OpenAiCompatProvider

__all__ = [
    "OFFICIAL_VOCAL_TAGS",
    "BreezeCppProvider",
    "OpenAiCompatProvider",
    "RealtimePriorityGate",
    "TtsProvider",
    "select_cfg_scale",
]
