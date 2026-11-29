"""OpenAI-compatible speech provider.

Speaks the OpenAI ``/audio/speech`` protocol (plus the ``instructions`` and
``seed`` extensions used by CosyVoice / IndexTTS2 style servers) and normalizes
every response to raw 16-bit little-endian mono PCM at
:data:`app.pipeline.audio_post.SAMPLE_RATE`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from ..pipeline.audio_post import (
    SAMPLE_RATE,
    decode_audio_to_pcm,
    strip_wav_header_if_needed,
)
from .base import TtsProvider

DEFAULT_VOICES: tuple[dict[str, Any], ...] = (
    {
        "voice_id": "zh_male_narrator",
        "name": "旁白·沉稳男声",
        "description": "沉稳清晰的中文旁白男声",
        "voice_type": "personal",
        "gender": "M",
        "ageGroup": "adult",
    },
    {
        "voice_id": "zh_female_narrator",
        "name": "旁白·温柔女声",
        "description": "温柔清澈的中文旁白女声",
        "voice_type": "personal",
        "gender": "F",
        "ageGroup": "adult",
    },
)


class OpenAiCompatProvider(TtsProvider):
    """Client for any server exposing an OpenAI-style speech endpoint."""

    provider_name: str = "openai-compat"

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = "",
        model: str = "tts-1",
        response_format: str = "wav",
        voices: Sequence[Mapping[str, Any]] | None = None,
        ffmpeg_bin: str = "",
        provider_name: str = "openai-compat",
        timeout: float = 120.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.response_format = response_format
        self.voices = [dict(voice) for voice in (voices or ())]
        self.ffmpeg_bin = ffmpeg_bin
        self.provider_name = provider_name
        self._owns_client = http_client is None
        # trust_env=False is essential: a Windows system proxy must never
        # hijack requests to a local OpenAI-compatible server.
        self._client = http_client or httpx.AsyncClient(
            trust_env=False, timeout=timeout
        )

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            return {}
        return {"Authorization": f"Bearer {self.api_key}"}

    async def health(self) -> dict[str, Any]:
        try:
            response = await self._client.get(f"{self.base_url}/health")
            if response.status_code == 404:
                response = await self._client.get(f"{self.base_url}/models")
        except Exception as exc:  # network errors must not escape
            return {"status": "unavailable", "error": str(exc)}
        if 200 <= response.status_code < 300:
            return {
                "status": "ok",
                "provider": self.provider_name,
                "base_url": self.base_url,
            }
        return {
            "status": "unavailable",
            "error": f"HTTP {response.status_code}",
        }

    async def list_voices(self) -> list[dict[str, Any]]:
        if self.voices:
            return [dict(voice) for voice in self.voices]
        try:
            response = await self._client.get(
                f"{self.base_url}/voices", headers=self._headers()
            )
            response.raise_for_status()
            payload = response.json()
        except Exception:
            return [dict(voice) for voice in DEFAULT_VOICES]
        if isinstance(payload, Mapping):
            voices = payload.get("voices") or []
        elif isinstance(payload, list):
            voices = payload
        else:
            voices = []
        remote = [dict(voice) for voice in voices if isinstance(voice, Mapping)]
        return remote or [dict(voice) for voice in DEFAULT_VOICES]

    async def synthesize_pcm(
        self,
        text: str,
        voice_id: str,
        instruction: str = "",
        cfg_scale: float | None = None,
        seed: int | None = None,
        split_chars: int = 150,
    ) -> bytes:
        body: dict[str, Any] = {
            "model": self.model,
            "input": text,
            "voice": voice_id,
            "response_format": self.response_format,
        }
        if instruction:
            body["instructions"] = instruction
        if seed is not None:
            body["seed"] = int(seed)
        response = await self._client.post(
            f"{self.base_url}/audio/speech",
            json=body,
            headers=self._headers(),
        )
        response.raise_for_status()
        audio = response.content
        if self.response_format == "pcm" and not audio.startswith(b"RIFF"):
            return audio
        if audio.startswith(b"RIFF"):
            pcm, rate = strip_wav_header_if_needed(audio, SAMPLE_RATE)
            if rate == SAMPLE_RATE:
                return pcm
            return decode_audio_to_pcm(audio, SAMPLE_RATE, self.ffmpeg_bin)
        return decode_audio_to_pcm(audio, SAMPLE_RATE, self.ffmpeg_bin)

    async def synthesize_design_pcm(
        self,
        text: str,
        voice_description: str,
        cfg_scale: float = 3.5,
        seed: int | None = None,
    ) -> bytes:
        raise NotImplementedError(
            "OpenAiCompatProvider does not support voice design"
        )

    async def register_voice(
        self,
        name: str,
        ref_audio_wav: bytes,
        ref_text: str,
        description: str = "",
        metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError(
            "OpenAiCompatProvider does not support voice registration"
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


__all__ = ["DEFAULT_VOICES", "OpenAiCompatProvider"]
