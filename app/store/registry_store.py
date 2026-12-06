"""Remote voice registry: cached multi-source index, diff and installer.

The store is deliberately transport agnostic: production traffic uses a
proxy-aware :class:`httpx.AsyncClient`, while tests inject an
``httpx.AsyncBaseTransport`` so no real network request is ever required.

Only ``https://`` registry/download URLs are accepted.  Plain ``http://`` is
tolerated for loopback hosts and for injected (offline test) transports.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from ..schemas import VoiceProfile

REGISTRY_CACHE_DIRNAME = "registry_cache"
REGISTRY_SAMPLES_DIRNAME = "samples"
REGISTRY_JSON_FILENAME = "registry.json"
BREEZE_SUFFIX = ".breeze"
SAMPLE_SUFFIX = ".opus"

REGISTRY_JSON_MAX_BYTES = 10 * 1024 * 1024
BREEZE_MAX_BYTES = 5 * 1024 * 1024
SAMPLE_MAX_BYTES = 2 * 1024 * 1024

MAX_DOWNLOAD_ATTEMPTS = 3
_DEFAULT_TIMEOUT_SEC = 30.0

logger = logging.getLogger(__name__)


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _tags(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw = value
    elif isinstance(value, str) and value.strip():
        raw = [value]
    else:
        return []
    tags: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = _text(item)
        if text and text not in seen:
            seen.add(text)
            tags.append(text)
    return tags


def _flag(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"true", "1", "yes", "y", "是"}


def _number(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RegistryStore:
    """Fetch, cache and install voices published through ``registry.json``."""

    def __init__(
        self,
        data_dir: Path | str,
        voice_store: VoiceStore,
        *,
        engine_compat: str = "breeze-tts-2",
        cache_ttl_sec: int = 3600,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.voice_store = voice_store
        self.engine_compat = _text(engine_compat, "breeze-tts-2")
        self.cache_ttl_sec = max(int(cache_ttl_sec), 0)
        self._transport = transport

        self.cache_dir = self.data_dir / REGISTRY_CACHE_DIRNAME
        self.samples_cache_dir = self.cache_dir / REGISTRY_SAMPLES_DIRNAME
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.samples_cache_dir.mkdir(parents=True, exist_ok=True)

        self._client = httpx.AsyncClient(
            trust_env=True,
            follow_redirects=True,
            timeout=_DEFAULT_TIMEOUT_SEC,
            transport=self._transport,
        )

        self._voices: list[dict[str, Any]] = []
        self._packs: list[dict[str, Any]] = []
        self._sources: list[dict[str, Any]] = []
        self._voice_index: dict[str, dict[str, Any]] = {}
        self._pack_index: dict[str, dict[str, Any]] = {}
        self._source_index: dict[str, dict[str, Any]] = {}
        self._source_errors: list[dict[str, Any]] = []
        self._updated_at = ""
        self._loaded_at = 0.0

    # -- lifecycle ------------------------------------------------------
    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "RegistryStore":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.aclose()

    @property
    def voices(self) -> list[dict[str, Any]]:
        return list(self._voices)

    @property
    def packs(self) -> list[dict[str, Any]]:
        return list(self._packs)

    @property
    def sources(self) -> list[dict[str, Any]]:
        return list(self._sources)

    @property
    def source_errors(self) -> list[dict[str, Any]]:
        return list(self._source_errors)

    @property
    def has_index(self) -> bool:
        return bool(self._loaded_at)

    # -- cache paths ----------------------------------------------------
    @staticmethod
    def cache_key(url: str) -> str:
        return hashlib.sha256(str(url).encode("utf-8")).hexdigest()[:16]

    def cache_json_path(self, url: str) -> Path:
        return self.cache_dir / f"{self.cache_key(url)}.json"

    def cache_meta_path(self, url: str) -> Path:
        return self.cache_dir / f"{self.cache_key(url)}.meta.json"

    def cache_sample_path(self, voice_id: str) -> Path:
        return self.samples_cache_dir / f"{voice_id}{SAMPLE_SUFFIX}"

    # -- URL / size guards ---------------------------------------------
    def validate_url(self, url: str) -> str:
        text = _text(url)
        parsed = urlparse(text)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if not text or not host:
            raise ValueError(f"Invalid URL: {url!r}")
        if scheme == "https":
            return text
        if scheme == "http":
            if self._transport is not None or host in {"127.0.0.1", "localhost"}:
                return text
            raise ValueError(
                "Only https:// registry URLs are allowed (http:// is limited "
                "to 127.0.0.1 / localhost)"
            )
        raise ValueError(f"Unsupported URL scheme: {scheme or '(none)'}: {url!r}")

    def _resolve_url(self, base_url: str, candidate: str) -> str:
        text = _text(candidate)
        if not text:
            return ""
        resolved = urljoin(_text(base_url), text) if base_url else text
        return self.validate_url(resolved)

    @staticmethod
    def _guard_response_size(
        response: httpx.Response, max_bytes: int, label: str
    ) -> bytes:
        declared = response.headers.get("content-length")
        if declared:
            try:
                declared_bytes = int(declared)
            except (TypeError, ValueError):
                declared_bytes = None
            if declared_bytes is not None and declared_bytes > max_bytes:
                raise ValueError(
                    f"{label} exceeds the {max_bytes} byte size limit"
                )
        data = response.content
        if len(data) > max_bytes:
            raise ValueError(
                f"{label} exceeds the {max_bytes} byte size limit"
            )
        return data

    # -- registry schema ------------------------------------------------
    @staticmethod
    def _validate_registry_payload(payload: Any) -> None:
        if not isinstance(payload, dict):
            raise ValueError("registry.json must be a JSON object")
        voices = payload.get("voices", [])
        if voices is None:
            voices = []
        if not isinstance(voices, list):
            raise ValueError("registry.json 'voices' must be a list")
        for item in voices:
            if not isinstance(item, dict):
                raise ValueError("registry.json 'voices' entries must be objects")
            if not _text(item.get("voice_id")):
                raise ValueError("registry.json voice entry is missing voice_id")
        packs = payload.get("packs", [])
        if packs is None:
            packs = []
        if not isinstance(packs, list):
            raise ValueError("registry.json 'packs' must be a list")
        for item in packs:
            if not isinstance(item, dict):
                raise ValueError("registry.json 'packs' entries must be objects")

    # -- cache I/O ------------------------------------------------------
    def _read_cache(
        self, url: str
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        json_path = self.cache_json_path(url)
        if not json_path.is_file():
            return None, {}
        try:
            payload = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, {}
        if not isinstance(payload, dict):
            return None, {}
        meta: dict[str, Any] = {}
        meta_path = self.cache_meta_path(url)
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
            if isinstance(loaded, dict):
                meta = loaded
        return payload, meta

    def _source_info(
        self,
        url: str,
        meta: Mapping[str, Any],
        payload: Mapping[str, Any],
        *,
        from_cache: bool,
        stale: bool = False,
        not_modified: bool = False,
    ) -> dict[str, Any]:
        declared_engine = _text(payload.get("engine_compat"))
        return {
            "url": url,
            "registry_id": _text(meta.get("registry_id"))
            or _text(payload.get("registry_id"))
            or url,
            "name": _text(payload.get("name")),
            "engine_compat": declared_engine,
            "compatible": not declared_engine
            or declared_engine == self.engine_compat,
            "fetched_at": _number(meta.get("fetched_at")),
            "from_cache": from_cache,
            "stale": stale,
            "not_modified": not_modified,
            "updated_at": _text(payload.get("updated_at")),
            "version": _text(payload.get("version")),
        }

    async def _fetch_source(
        self, url: str, *, force_refresh: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        cached_payload, cached_meta = self._read_cache(url)
        fetched_at = _number(cached_meta.get("fetched_at"))
        fresh = (
            cached_payload is not None
            and (time.time() - fetched_at) < self.cache_ttl_sec
        )
        if fresh and not force_refresh:
            return cached_payload, self._source_info(
                url, cached_meta, cached_payload, from_cache=True
            )

        headers: dict[str, str] = {}
        etag = _text(cached_meta.get("etag"))
        if etag:
            headers["If-None-Match"] = etag
        response = await self._client.get(url, headers=headers)

        if response.status_code == 304:
            if cached_payload is None:
                raise ValueError(
                    "Registry server returned 304 but no cached copy exists"
                )
            meta = dict(cached_meta)
            meta.update(
                {
                    "etag": _text(response.headers.get("etag")) or etag,
                    "fetched_at": time.time(),
                    "url": url,
                    "registry_id": _text(meta.get("registry_id"))
                    or _text(cached_payload.get("registry_id")),
                    "engine_compat": _text(meta.get("engine_compat"))
                    or _text(cached_payload.get("engine_compat")),
                }
            )
            self._atomic_write_json(self.cache_meta_path(url), meta)
            return cached_payload, self._source_info(
                url, meta, cached_payload, from_cache=True, not_modified=True
            )

        if response.status_code < 200 or response.status_code >= 300:
            raise ValueError(
                f"Registry request failed with HTTP {response.status_code}"
            )

        data = self._guard_response_size(
            response, REGISTRY_JSON_MAX_BYTES, "registry.json"
        )
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"Invalid registry JSON: {exc}") from exc
        self._validate_registry_payload(payload)

        meta = {
            "etag": _text(response.headers.get("etag")),
            "fetched_at": time.time(),
            "url": url,
            "registry_id": _text(payload.get("registry_id")),
            "engine_compat": _text(payload.get("engine_compat")),
        }
        self._atomic_write_bytes(self.cache_json_path(url), data)
        self._atomic_write_json(self.cache_meta_path(url), meta)
        return payload, self._source_info(
            url, meta, payload, from_cache=False
        )

    # -- normalisation --------------------------------------------------
    def _normalise_voice(
        self, raw: Mapping[str, Any], url: str, info: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        voice_id = _text(raw.get("voice_id"))
        if not voice_id or not self.voice_store.is_safe_voice_id(voice_id):
            return None
        entry = dict(raw)
        version = _text(raw.get("version") or raw.get("registry_version"))
        pack_ids = _tags(raw.get("pack_ids"))
        pack_name = _text(raw.get("pack_name"))
        if not pack_name and pack_ids:
            pack_name = pack_ids[0]
        if pack_name and pack_name not in pack_ids:
            pack_ids.append(pack_name)
        gender = _text(raw.get("gender"), "U").upper()
        if gender not in {"M", "F", "U"}:
            gender = "U"
        is_narrator = _flag(raw.get("is_narrator"))
        entry.update(
            {
                "voice_id": voice_id,
                "name": _text(raw.get("name"), voice_id),
                "description": _text(raw.get("description")),
                "version": version,
                "registry_version": version,
                "gender": gender,
                "age": _text(
                    raw.get("age")
                    or raw.get("ageGroup")
                    or raw.get("age_group")
                ),
                "category": _text(raw.get("category"))
                or ("narrator" if is_narrator else "character"),
                "language": _text(raw.get("language"), "zh"),
                "is_narrator": is_narrator,
                "tags": _tags(raw.get("tags")),
                "timbre_tags": _tags(raw.get("timbre_tags")),
                "persona_tags": _tags(raw.get("persona_tags")),
                "genres": _tags(raw.get("genres")),
                "pack_name": pack_name,
                "pack_ids": pack_ids,
                "origin_type": _text(raw.get("origin_type"), "custom"),
                "sample_text": _text(raw.get("sample_text")),
                "base_cps": raw.get("base_cps"),
                "breeze_url": _text(raw.get("breeze_url")),
                "breeze_sha256": _text(raw.get("breeze_sha256")),
                "breeze_size_bytes": raw.get("breeze_size_bytes"),
                "sample_url": _text(raw.get("sample_url")),
                "sample_sha256": _text(raw.get("sample_sha256")),
                "registry_id": _text(info.get("registry_id")),
                "registry_source": _text(info.get("registry_id")),
                "source_url": url,
                "engine_compat": _text(info.get("engine_compat")),
                "compatible": bool(info.get("compatible", True)),
            }
        )
        return entry

    def _normalise_pack(
        self, raw: Mapping[str, Any], url: str, info: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        pack_id = _text(raw.get("pack_id"))
        if not pack_id:
            return None
        entry = dict(raw)
        entry.update(
            {
                "pack_id": pack_id,
                "name": _text(raw.get("name"), pack_id),
                "description": _text(raw.get("description")),
                "count": int(raw.get("count") or 0),
                "registry_id": _text(info.get("registry_id")),
                "registry_source": _text(info.get("registry_id")),
                "source_url": url,
                "engine_compat": _text(info.get("engine_compat")),
                "compatible": bool(info.get("compatible", True)),
            }
        )
        return entry

    def _normalise_registry(
        self,
        payload: Mapping[str, Any],
        url: str,
        info: Mapping[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        voices: list[dict[str, Any]] = []
        for raw in payload.get("voices") or []:
            if not isinstance(raw, Mapping):
                continue
            entry = self._normalise_voice(raw, url, info)
            if entry is not None:
                voices.append(entry)
        packs: list[dict[str, Any]] = []
        for raw in payload.get("packs") or []:
            if not isinstance(raw, Mapping):
                continue
            entry = self._normalise_pack(raw, url, info)
            if entry is not None:
                packs.append(entry)
        return voices, packs

    # -- multi-source fetch --------------------------------------------
    async def fetch_registries(
        self,
        urls: Sequence[str],
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        requested: list[str] = []
        for raw in urls or []:
            text = _text(raw)
            if text and text not in requested:
                requested.append(text)

        source_errors: list[dict[str, Any]] = []
        sources: list[dict[str, Any]] = []
        merged_voices: dict[str, dict[str, Any]] = {}
        merged_packs: dict[str, dict[str, Any]] = {}

        for url in requested:
            payload: dict[str, Any] | None = None
            info: dict[str, Any] | None = None
            failure = False
            try:
                self.validate_url(url)
                payload, info = await self._fetch_source(
                    url, force_refresh=force_refresh
                )
            except Exception as exc:  # noqa: BLE001 - per-source isolation
                failure = True
                source_errors.append(
                    {
                        "url": url,
                        "error": str(exc) or exc.__class__.__name__,
                    }
                )
                cached_payload, cached_meta = self._read_cache(url)
                if cached_payload is not None:
                    payload = cached_payload
                    info = self._source_info(
                        url,
                        cached_meta,
                        cached_payload,
                        from_cache=True,
                        stale=True,
                    )
            if payload is None or info is None:
                continue
            try:
                voices, packs = self._normalise_registry(payload, url, info)
            except Exception as exc:  # noqa: BLE001 - cached payload can be bad
                if not failure:
                    source_errors.append(
                        {
                            "url": url,
                            "error": str(exc) or exc.__class__.__name__,
                        }
                    )
                continue
            info["voice_count"] = len(voices)
            info["pack_count"] = len(packs)
            sources.append(info)
            for voice in voices:
                merged_voices.setdefault(voice["voice_id"], voice)
            for pack in packs:
                merged_packs.setdefault(pack["pack_id"], pack)

        self._voices = list(merged_voices.values())
        self._packs = list(merged_packs.values())
        self._sources = sources
        self._voice_index = {entry["voice_id"]: entry for entry in self._voices}
        self._pack_index = {entry["pack_id"]: entry for entry in self._packs}
        self._source_index = {entry["url"]: entry for entry in sources}
        self._source_errors = source_errors
        self._updated_at = max(
            (_text(source.get("updated_at")) for source in sources), default=""
        )
        self._loaded_at = time.time()

        declared_engine = next(
            (
                _text(source.get("engine_compat"))
                for source in sources
                if _text(source.get("engine_compat"))
            ),
            "",
        )
        return {
            "voices": list(self._voices),
            "packs": list(self._packs),
            "sources": list(self._sources),
            "source_errors": source_errors,
            "compatible": all(
                bool(source.get("compatible", True)) for source in sources
            ),
            "engine_compat": declared_engine or self.engine_compat,
            "local_engine_compat": self.engine_compat,
            "updated_at": self._updated_at,
            "count": len(self._voices),
        }

    # -- local diff -----------------------------------------------------
    def diff_with_local(
        self,
        registry_voices: Sequence[dict[str, Any]],
        local_voices: Sequence[VoiceProfile | Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        local_map: dict[str, Mapping[str, Any]] = {}
        if local_voices is None:
            for entry in self.voice_store.load_catalog():
                voice_id = _text(entry.get("voice_id"))
                if voice_id:
                    local_map[voice_id] = entry
        else:
            for item in local_voices:
                if isinstance(item, VoiceProfile):
                    data: Mapping[str, Any] = item.model_dump()
                elif isinstance(item, Mapping):
                    data = item
                elif hasattr(item, "voice_id"):
                    data = {
                        key: getattr(item, key, None)
                        for key in (
                            "voice_id",
                            "source",
                            "registry_version",
                            "breeze_sha256",
                        )
                    }
                else:
                    continue
                voice_id = _text(data.get("voice_id") or data.get("id"))
                if voice_id:
                    local_map[voice_id] = data

        results: list[dict[str, Any]] = []
        for raw in registry_voices or []:
            if not isinstance(raw, Mapping):
                continue
            voice_id = _text(raw.get("voice_id") or raw.get("id"))
            if not voice_id:
                continue
            entry = dict(raw)
            entry["voice_id"] = voice_id
            local = local_map.get(voice_id)
            breeze_exists = (
                self.voice_store.is_safe_voice_id(voice_id)
                and (self.voice_store.voices_dir / f"{voice_id}{BREEZE_SUFFIX}").is_file()
            )
            if local is None and not breeze_exists:
                entry["status"] = "not_installed"
                entry["conflict_custom"] = False
            else:
                source = _text((local or {}).get("source"), "custom").lower()
                if source == "custom":
                    entry["status"] = "installed"
                    entry["conflict_custom"] = True
                else:
                    remote_version = _text(
                        raw.get("version") or raw.get("registry_version")
                    )
                    local_version = _text((local or {}).get("registry_version"))
                    remote_sha = _text(raw.get("breeze_sha256"))
                    local_sha = _text((local or {}).get("breeze_sha256"))
                    update_available = (
                        bool(remote_version) and remote_version != local_version
                    ) or (
                        bool(remote_sha)
                        and remote_sha.lower() != local_sha.lower()
                    )
                    entry["status"] = (
                        "update_available" if update_available else "installed"
                    )
                    entry["conflict_custom"] = False
            results.append(entry)
        return results

    # -- downloads ------------------------------------------------------
    async def _download(
        self,
        url: str,
        *,
        base_url: str,
        max_bytes: int,
        expected_sha256: str,
    ) -> bytes:
        resolved = self._resolve_url(base_url, url)
        if not resolved:
            raise ValueError("Missing download URL")
        response = await self._client.get(resolved)
        if response.status_code < 200 or response.status_code >= 300:
            raise ValueError(f"Download failed with HTTP {response.status_code}")
        data = self._guard_response_size(response, max_bytes, resolved)
        if not data:
            raise ValueError(f"Downloaded file is empty: {resolved}")
        expected = _text(expected_sha256).lower()
        if expected:
            actual = _sha256(data)
            if actual != expected:
                raise ValueError(
                    f"sha256 mismatch for {resolved}: expected {expected}, got {actual}"
                )
        return data

    async def _download_with_retry(
        self,
        url: str,
        *,
        base_url: str,
        max_bytes: int,
        expected_sha256: str,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> bytes:
        last_error: Exception | None = None
        for attempt in range(MAX_DOWNLOAD_ATTEMPTS):
            if is_cancelled is not None and is_cancelled():
                raise RuntimeError("Download cancelled")
            try:
                return await self._download(
                    url,
                    base_url=base_url,
                    max_bytes=max_bytes,
                    expected_sha256=expected_sha256,
                )
            except Exception as exc:  # noqa: BLE001 - retried below
                last_error = exc
                if attempt + 1 < MAX_DOWNLOAD_ATTEMPTS:
                    await asyncio.sleep(0.05 * (attempt + 1))
        assert last_error is not None
        raise last_error

    # -- installation ---------------------------------------------------
    async def install_voices(
        self,
        voice_ids: Sequence[str],
        *,
        urls: Sequence[str] = (),
        concurrency: int = 4,
        on_progress: Callable[[int, int, str], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        requested: list[str] = []
        for raw in voice_ids or []:
            voice_id = _text(raw)
            if voice_id and voice_id not in requested:
                requested.append(voice_id)

        if urls and (not self._voices or any(
            voice_id not in self._voice_index for voice_id in requested
        )):
            await self.fetch_registries(urls)

        result: dict[str, Any] = {
            "installed": [],
            "updated": [],
            "skipped": [],
            "failed": [],
            "needs_restart": False,
        }
        if not requested:
            return result

        limit = max(int(concurrency or 1), 1)
        semaphore = asyncio.Semaphore(limit)
        total = len(requested)

        async def _install_one(index: int, voice_id: str) -> dict[str, Any]:
            if on_progress is not None:
                with contextlib.suppress(Exception):
                    on_progress(index, total, voice_id)
            if is_cancelled is not None and is_cancelled():
                return {
                    "status": "failed",
                    "voice_id": voice_id,
                    "error": "cancelled",
                }
            if not self.voice_store.is_safe_voice_id(voice_id):
                return {
                    "status": "failed",
                    "voice_id": voice_id,
                    "error": "Invalid voice_id",
                }
            entry = self._voice_index.get(voice_id)
            if entry is None:
                return {
                    "status": "failed",
                    "voice_id": voice_id,
                    "error": "Voice is not present in the loaded registry",
                }
            if entry.get("compatible") is False:
                return {
                    "status": "failed",
                    "voice_id": voice_id,
                    "error": (
                        "engine_compat mismatch: registry requires "
                        f"{_text(entry.get('engine_compat'), 'unknown')}, "
                        f"current engine is {self.engine_compat}"
                    ),
                }

            existing = self.voice_store.get_voice(voice_id)
            if existing is not None and _text(
                existing.get("source")
            ).lower() == "custom":
                return {"status": "skipped", "voice_id": voice_id}

            breeze_path = (
                self.voice_store.voices_dir / f"{voice_id}{BREEZE_SUFFIX}"
            )
            is_update = existing is not None or breeze_path.is_file()

            async with semaphore:
                try:
                    breeze_bytes = await self._download_with_retry(
                        entry.get("breeze_url", ""),
                        base_url=_text(entry.get("source_url")),
                        max_bytes=BREEZE_MAX_BYTES,
                        expected_sha256=_text(entry.get("breeze_sha256")),
                        is_cancelled=is_cancelled,
                    )
                    if is_cancelled is not None and is_cancelled():
                        raise RuntimeError("cancelled")
                    self._atomic_write_bytes(breeze_path, breeze_bytes)

                    sample_url = _text(entry.get("sample_url"))
                    if sample_url:
                        try:
                            sample_bytes = await self._download_with_retry(
                                sample_url,
                                base_url=_text(entry.get("source_url")),
                                max_bytes=SAMPLE_MAX_BYTES,
                                expected_sha256=_text(
                                    entry.get("sample_sha256")
                                ),
                                is_cancelled=is_cancelled,
                            )
                            self._atomic_write_bytes(
                                self.voice_store.sample_opus_path(voice_id),
                                sample_bytes,
                            )
                        except Exception as exc:  # noqa: BLE001 - optional
                            logger.warning(
                                "Registry sample download failed for %s: %s",
                                voice_id,
                                exc,
                            )

                    version = _text(entry.get("registry_version"))
                    self.voice_store.save_voice_metadata(
                        voice_id,
                        _text(entry.get("name"), voice_id),
                        _text(entry.get("description")),
                        _text(entry.get("voice_type"), "personal"),
                        tags=_tags(entry.get("tags")),
                        is_narrator=_flag(entry.get("is_narrator")),
                        gender=_text(entry.get("gender"), "U"),
                        age=_text(entry.get("age")),
                        language=_text(entry.get("language"), "zh"),
                        category=_text(entry.get("category")),
                        source="registry",
                        registry_version=version,
                        registry_source=_text(entry.get("registry_source")),
                        breeze_sha256=_sha256(breeze_bytes),
                        origin_type=_text(entry.get("origin_type"), "custom"),
                        archived=False,
                        timbre_tags=_tags(entry.get("timbre_tags")),
                        persona_tags=_tags(entry.get("persona_tags")),
                        genres=_tags(entry.get("genres")),
                        base_cps=entry.get("base_cps"),
                        pack_name=_text(entry.get("pack_name")),
                        sample_text=_text(entry.get("sample_text")),
                    )
                except Exception as exc:  # noqa: BLE001 - reported per voice
                    return {
                        "status": "failed",
                        "voice_id": voice_id,
                        "error": str(exc) or exc.__class__.__name__,
                    }
            return {
                "status": "updated" if is_update else "installed",
                "voice_id": voice_id,
            }

        outcomes = await asyncio.gather(
            *(
                _install_one(index, voice_id)
                for index, voice_id in enumerate(requested, start=1)
            )
        )
        for outcome in outcomes:
            status = outcome["status"]
            if status == "failed":
                result["failed"].append(
                    {
                        "voice_id": outcome["voice_id"],
                        "error": outcome.get("error", "Unknown error"),
                    }
                )
            elif status == "skipped":
                result["skipped"].append(outcome["voice_id"])
            else:
                result[status].append(outcome["voice_id"])
        result["needs_restart"] = bool(result["installed"] or result["updated"])
        return result

    # -- sample proxy ---------------------------------------------------
    async def get_or_fetch_sample_opus(
        self,
        voice_id: str,
        *,
        urls: Sequence[str] = (),
    ) -> bytes | None:
        voice_id = _text(voice_id)
        if not self.voice_store.is_safe_voice_id(voice_id):
            return None

        local_path = self.voice_store.sample_opus_path(voice_id)
        if local_path.is_file():
            try:
                return local_path.read_bytes()
            except OSError:
                return None

        cache_path = self.cache_sample_path(voice_id)
        if cache_path.is_file():
            try:
                return cache_path.read_bytes()
            except OSError:
                return None

        if urls and (not self._voices or voice_id not in self._voice_index):
            await self.fetch_registries(urls)

        entry = self._voice_index.get(voice_id)
        if entry is None:
            return None
        sample_url = _text(entry.get("sample_url"))
        if not sample_url:
            return None
        try:
            data = await self._download_with_retry(
                sample_url,
                base_url=_text(entry.get("source_url")),
                max_bytes=SAMPLE_MAX_BYTES,
                expected_sha256=_text(entry.get("sample_sha256")),
            )
        except Exception as exc:  # noqa: BLE001 - proxy degrades to 404
            logger.warning(
                "Registry sample fetch failed for %s: %s", voice_id, exc
            )
            return None
        self._atomic_write_bytes(cache_path, data)
        return data

    # -- atomic writes --------------------------------------------------
    @staticmethod
    def _atomic_write_bytes(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    @classmethod
    def _atomic_write_json(cls, path: Path, payload: Any) -> None:
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        cls._atomic_write_bytes(path, text.encode("utf-8"))


__all__ = [
    "BREEZE_MAX_BYTES",
    "MAX_DOWNLOAD_ATTEMPTS",
    "REGISTRY_CACHE_DIRNAME",
    "REGISTRY_JSON_MAX_BYTES",
    "REGISTRY_SAMPLES_DIRNAME",
    "RegistryStore",
    "SAMPLE_MAX_BYTES",
]
