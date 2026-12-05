"""HTTP provider for HoppouAI/Breeze-TTS-2.cpp (``breeze-server`` v0.1.7)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import time
from typing import Any, AsyncIterator

import httpx

from ..pipeline.audio_post import SAMPLE_RATE, strip_wav_header_if_needed
from .base import TtsProvider

OFFICIAL_VOCAL_TAGS = ("[笑]", "[叹气]", "[咳嗽]", "[清嗓子]")
_SAFE_UPSTREAM_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_BUSY_RETRY_DELAYS = (0.3, 0.6, 1.2, 2.0)


def select_cfg_scale(
    instruction: str,
    requested_cfg: float | None = None,
    text: str = "",
    default_dialogue_cfg: float = 2.5,
    emotion_level: str = "",
    mild_dialogue_cfg: float = 1.7,
) -> float:
    """Pick a CFG scale for a request, skipping the double pass for narration.

    Plain narration (no instruction and no official vocal tag in the text) uses
    ``1.0``.  Expressive requests use the caller's value clamped to
    ``[1.2, 3.5]`` when it is greater than 1.  Mild dialogue without a vocal tag
    uses ``mild_dialogue_cfg``; everything else uses ``default_dialogue_cfg``.
    """
    has_instruction = bool(instruction and instruction.strip())
    has_vocal_tag = any(tag in (text or "") for tag in OFFICIAL_VOCAL_TAGS)
    if not has_instruction and not has_vocal_tag:
        return 1.0
    if requested_cfg is not None and float(requested_cfg) > 1.0:
        return float(min(max(float(requested_cfg), 1.2), 3.5))
    if str(emotion_level or "").strip().lower() == "mild" and not has_vocal_tag:
        return float(mild_dialogue_cfg)
    return float(default_dialogue_cfg)


class RealtimePriorityGate:
    """Serialize realtime synthesis and leave a short cooldown after release."""

    def __init__(self, cooldown_sec: float = 0.15) -> None:
        self.cooldown_sec = max(float(cooldown_sec), 0.0)
        self._lock = asyncio.Lock()
        self._active = 0
        self._last_release = 0.0
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def is_realtime_active(self) -> bool:
        return self._active > 0

    async def acquire(self) -> None:
        await self._lock.acquire()
        try:
            if self._last_release:
                remaining = self.cooldown_sec - (time.monotonic() - self._last_release)
                if remaining > 0:
                    await asyncio.sleep(remaining)
            self._active += 1
            self._idle.clear()
        except BaseException:
            if self._lock.locked():
                self._lock.release()
            raise

    def release(self) -> None:
        if self._active > 0:
            self._active -= 1
        if self._active == 0:
            self._last_release = time.monotonic()
            self._idle.set()
        if self._lock.locked():
            try:
                self._lock.release()
            except RuntimeError:  # pragma: no cover - defensive
                pass

    @contextlib.asynccontextmanager
    async def hold(self) -> AsyncIterator["RealtimePriorityGate"]:
        await self.acquire()
        try:
            yield self
        finally:
            self.release()

    async def wait_for_idle(self, timeout: float | None = None) -> bool:
        """Wait until no realtime request is active. Returns False on timeout."""
        if self._active == 0 and not self._lock.locked():
            return True
        try:
            if timeout is None:
                await self._idle.wait()
            else:
                await asyncio.wait_for(self._idle.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return False
        return True


def _form_fields(fields: dict[str, Any]) -> dict[str, tuple[None, str]]:
    return {
        key: (None, value if isinstance(value, str) else str(value))
        for key, value in fields.items()
        if value is not None
    }


class BreezeCppProvider(TtsProvider):
    """Client for the local ``breeze-server`` HTTP API."""

    provider_name = "breeze-cpp"

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8080",
        *,
        timeout: float = 120.0,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        gate: RealtimePriorityGate | None = None,
        default_dialogue_cfg: float = 2.5,
        default_design_cfg: float = 3.5,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.default_dialogue_cfg = float(default_dialogue_cfg)
        self.default_design_cfg = float(default_design_cfg)
        self.gate = gate
        self._owns_client = client is None
        # trust_env=False is essential: a Windows system proxy must never
        # hijack requests to 127.0.0.1.
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            trust_env=False,
            transport=transport,
            follow_redirects=True,
        )

    async def _post_speech(
        self, fields: dict[str, Any], timeout: float | None = None
    ) -> bytes:
        response: httpx.Response | None = None
        for attempt in range(len(_BUSY_RETRY_DELAYS) + 1):
            response = await self._client.post(
                "/v1/audio/speech",
                files=_form_fields(fields),
                timeout=timeout,
            )
            if response.status_code != 409:
                break
            if attempt < len(_BUSY_RETRY_DELAYS):
                await asyncio.sleep(_BUSY_RETRY_DELAYS[attempt])
        if response is None:  # pragma: no cover - defensive
            raise RuntimeError("breeze-server returned no response")
        response.raise_for_status()
        raw = response.content
        if not raw:
            raise RuntimeError("breeze-server returned empty audio")
        pcm, _ = strip_wav_header_if_needed(raw, SAMPLE_RATE)
        return pcm

    async def health(self) -> dict[str, Any]:
        response = await self._client.get("/health")
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict):
            return payload
        return {"status": "ok", "data": payload}

    async def list_voices(self) -> list[dict[str, Any]]:
        response = await self._client.get("/v1/voices")
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict):
            voices = payload.get("voices") or payload.get("data") or []
        else:
            voices = payload
        return [voice for voice in voices if isinstance(voice, dict)]

    async def synthesize_pcm(
        self,
        text: str,
        voice_id: str,
        instruction: str = "",
        cfg_scale: float | None = None,
        seed: int | None = None,
        split_chars: int = 150,
    ) -> bytes:
        cfg = select_cfg_scale(
            instruction,
            cfg_scale,
            text=text,
            default_dialogue_cfg=self.default_dialogue_cfg,
        )
        fields: dict[str, Any] = {
            "text": text,
            "voice_id": voice_id,
            "cfg_scale": f"{cfg:.4f}",
            "split_chars": int(split_chars),
        }
        if instruction and instruction.strip():
            fields["instruction"] = instruction
        if seed is not None:
            fields["seed"] = int(seed)
        return await self._post_speech(fields)

    async def synthesize_design_pcm(
        self,
        text: str,
        voice_description: str,
        cfg_scale: float = 3.5,
        seed: int | None = None,
    ) -> bytes:
        fields: dict[str, Any] = {
            "text": text,
            "instruction": voice_description,
            "cfg_scale": f"{float(cfg_scale):.4f}",
        }
        if seed is not None:
            fields["seed"] = int(seed)
        return await self._post_speech(fields)

    async def register_voice(
        self,
        name: str,
        ref_audio_wav: bytes,
        ref_text: str,
        description: str = "",
        metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        meta = dict(metadata or {})
        upstream_name = name.strip()
        if not _SAFE_UPSTREAM_NAME_RE.fullmatch(upstream_name):
            candidate = str(meta.get("voice_id") or "").strip()
            upstream_name = (
                candidate
                if _SAFE_UPSTREAM_NAME_RE.fullmatch(candidate)
                else f"voice_{secrets.token_hex(4)}"
            )
            meta.setdefault("display_name", name)
        files: dict[str, Any] = {
            "ref_audio": ("reference.wav", ref_audio_wav, "audio/wav"),
            "ref_text": (None, ref_text),
            "name": (None, upstream_name),
            "description": (None, description),
        }
        if meta:
            files["metadata"] = (None, json.dumps(meta, ensure_ascii=False))
        response = await self._client.post("/v1/voices", files=files)
        response.raise_for_status()
        if not response.content:
            return {"voice_id": "", "name": name, "description": description}
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError):
            return {"voice_id": "", "name": name, "description": description}
        if isinstance(payload, dict):
            payload.setdefault("name", name)
            payload.setdefault("description", description)
            return payload
        return {"voice_id": "", "name": name, "description": description}

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


__all__ = [
    "OFFICIAL_VOCAL_TAGS",
    "BreezeCppProvider",
    "RealtimePriorityGate",
    "select_cfg_scale",
]
