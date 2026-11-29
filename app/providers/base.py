"""Abstract TTS provider interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class TtsProvider(ABC):
    """Provider contract used by the HTTP layer.

    All PCM returned by ``synthesize_*`` methods is raw 16-bit little-endian
    mono audio (no WAV header) at :data:`app.pipeline.audio_post.SAMPLE_RATE`.
    """

    provider_name: str = "base"

    @abstractmethod
    async def health(self) -> dict[str, Any]:
        """Return upstream health information."""

    @abstractmethod
    async def list_voices(self) -> list[dict[str, Any]]:
        """Return voices known to the upstream server."""

    @abstractmethod
    async def synthesize_pcm(
        self,
        text: str,
        voice_id: str,
        instruction: str = "",
        cfg_scale: float | None = None,
        seed: int | None = None,
        split_chars: int = 150,
    ) -> bytes:
        """Synthesize speech with a saved voice and return raw PCM."""

    @abstractmethod
    async def synthesize_design_pcm(
        self,
        text: str,
        voice_description: str,
        cfg_scale: float = 3.5,
        seed: int | None = None,
    ) -> bytes:
        """Synthesize speech from a free-form voice description."""

    @abstractmethod
    async def register_voice(
        self,
        name: str,
        ref_audio_wav: bytes,
        ref_text: str,
        description: str = "",
        metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Register a reference voice on the upstream server."""

    async def close(self) -> None:
        """Release provider resources. Default is a no-op."""
        return None


__all__ = ["TtsProvider"]
