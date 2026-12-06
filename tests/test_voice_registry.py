"""Acceptance tests for the online voice registry (Batch 1).

Red line D: every HTTP call below is served by ``httpx.MockTransport``; the
suite must never touch the real network.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import StudioConfig
from app.engine_reload import EngineReloadCoordinator
from app.main import create_app
from app.providers.base import TtsProvider
from app.store.registry_store import MAX_DOWNLOAD_ATTEMPTS, RegistryStore
from app.store.voice_store import VoiceStore

REGISTRY_URL = "https://registry.test/registry.json"
DESKTOP_SECRET = "test-desktop-secret"
DESKTOP_HEADERS = {"X-Desktop-Secret": DESKTOP_SECRET}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _voice(
    voice_id: str,
    *,
    version: str = "1.0.0",
    breeze: bytes | None = None,
    sample: bytes | None = None,
    **extra: Any,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "voice_id": voice_id,
        "version": version,
        "name": extra.pop("name", voice_id),
        "description": "测试音色",
        "gender": "M",
        "age": "adult",
        "language": "zh",
        "is_narrator": False,
        "pack_name": "core_starter",
        "pack_ids": ["core_starter"],
        "origin_type": "design_curated",
        "base_cps": 4.5,
    }
    if breeze is not None:
        entry["breeze_sha256"] = _sha256(breeze)
    if sample is not None:
        entry["sample_sha256"] = _sha256(sample)
    entry.update(extra)
    return entry


def _registry_payload(
    voices: list[dict[str, Any]],
    *,
    registry_id: str = "test_registry",
    engine_compat: str = "breeze-tts-2",
    version: str = "2026.12.05",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "registry_id": registry_id,
        "name": "测试注册表",
        "engine_compat": engine_compat,
        "updated_at": "2026-12-05T12:00:00Z",
        "version": version,
        "packs": [],
        "voices": voices,
    }


def _voice_store(tmp_path: Path) -> VoiceStore:
    return VoiceStore(tmp_path / "voices", tmp_path / "seed_wavs")


def _make_store(
    tmp_path: Path,
    voice_store: VoiceStore,
    *,
    transport: httpx.AsyncBaseTransport,
    cache_ttl_sec: int = 3600,
    engine_compat: str = "breeze-tts-2",
) -> RegistryStore:
    return RegistryStore(
        tmp_path / "data",
        voice_store,
        engine_compat=engine_compat,
        cache_ttl_sec=cache_ttl_sec,
        transport=transport,
    )


# ---------------------------------------------------------------------------
# T1 -- cache, multi-source and engine compatibility
# ---------------------------------------------------------------------------


def test_etag_304_reuses_cache_and_force_refresh_updates(tmp_path: Path) -> None:
    etag = '"registry-v1"'
    server = {"version": "1.0.0"}
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if (
            request.headers.get("if-none-match") == etag
            and server["version"] == "1.0.0"
        ):
            return httpx.Response(304, headers={"etag": etag})
        payload = _registry_payload(
            [
                _voice(
                    "reg_cache",
                    version=server["version"],
                    name=f"缓存音色 {server['version']}",
                )
            ]
        )
        return httpx.Response(200, json=payload, headers={"etag": etag})

    voice_store = _voice_store(tmp_path)
    store = _make_store(
        tmp_path,
        voice_store,
        transport=httpx.MockTransport(handler),
        cache_ttl_sec=0,
    )

    async def scenario() -> None:
        first = await store.fetch_registries([REGISTRY_URL])
        assert first["sources"][0]["from_cache"] is False
        assert first["sources"][0]["not_modified"] is False
        assert first["voices"][0]["version"] == "1.0.0"

        cached = await store.fetch_registries([REGISTRY_URL])
        assert cached["sources"][0]["from_cache"] is True
        assert cached["sources"][0]["not_modified"] is True
        assert cached["voices"][0]["version"] == "1.0.0"

        server["version"] = "2.0.0"
        refreshed = await store.fetch_registries(
            [REGISTRY_URL], force_refresh=True
        )
        assert refreshed["sources"][0]["from_cache"] is False
        assert refreshed["sources"][0]["not_modified"] is False
        assert refreshed["voices"][0]["version"] == "2.0.0"

        await store.aclose()

    asyncio.run(scenario())

    assert len(calls) == 3
    assert calls[0].headers.get("if-none-match") is None
    assert calls[1].headers.get("if-none-match") == etag
    assert calls[2].headers.get("if-none-match") == etag


def test_diff_with_local_reports_three_states(tmp_path: Path) -> None:
    voice_store = _voice_store(tmp_path)
    voice_store.voices_dir.mkdir(parents=True, exist_ok=True)
    installed_breeze = b"installed-breeze"
    update_breeze = b"update-breeze"
    (voice_store.voices_dir / "reg_installed.breeze").write_bytes(installed_breeze)
    (voice_store.voices_dir / "reg_update.breeze").write_bytes(update_breeze)
    voice_store.save_voice_metadata(
        "reg_installed",
        "已装音色",
        source="registry",
        registry_version="1.0.0",
        breeze_sha256=_sha256(installed_breeze),
    )
    voice_store.save_voice_metadata(
        "reg_update",
        "可更新音色",
        source="registry",
        registry_version="1.0.0",
        breeze_sha256=_sha256(update_breeze),
    )
    store = _make_store(
        tmp_path,
        voice_store,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )

    try:
        results = store.diff_with_local(
            [
                _voice("reg_missing"),
                _voice("reg_installed", breeze=installed_breeze),
                _voice("reg_update", version="2.0.0", breeze=update_breeze),
            ]
        )
    finally:
        asyncio.run(store.aclose())

    statuses = {entry["voice_id"]: entry["status"] for entry in results}
    assert statuses == {
        "reg_missing": "not_installed",
        "reg_installed": "installed",
        "reg_update": "update_available",
    }


def test_multi_source_priority_and_error_isolation(tmp_path: Path) -> None:
    url_a = "https://a.registry.test/registry.json"
    url_b = "https://b.registry.test/registry.json"
    url_timeout = "https://timeout.registry.test/registry.json"
    url_error = "https://error.registry.test/registry.json"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == url_a:
            return httpx.Response(
                200,
                json=_registry_payload(
                    [
                        _voice("reg_shared", name="A 源优先"),
                        _voice("reg_only_a"),
                    ],
                    registry_id="source_a",
                ),
            )
        if url == url_b:
            return httpx.Response(
                200,
                json=_registry_payload(
                    [
                        _voice("reg_shared", version="9.9.9", name="B 源"),
                        _voice("reg_only_b"),
                    ],
                    registry_id="source_b",
                ),
            )
        if url == url_timeout:
            raise httpx.ReadTimeout("source timed out")
        if url == url_error:
            return httpx.Response(500, text="boom")
        raise AssertionError(f"unexpected request: {url}")

    voice_store = _voice_store(tmp_path)
    store = _make_store(
        tmp_path, voice_store, transport=httpx.MockTransport(handler)
    )

    async def scenario() -> dict[str, Any]:
        result = await store.fetch_registries(
            [url_a, url_b, url_timeout, url_error]
        )
        await store.aclose()
        return result

    result = asyncio.run(scenario())

    merged = {entry["voice_id"]: entry for entry in result["voices"]}
    assert set(merged) == {"reg_shared", "reg_only_a", "reg_only_b"}
    # The earlier source wins for a duplicated voice_id.
    assert merged["reg_shared"]["name"] == "A 源优先"
    assert merged["reg_shared"]["version"] == "1.0.0"

    assert [source["url"] for source in result["sources"]] == [url_a, url_b]
    errors = {entry["url"]: entry["error"] for entry in result["source_errors"]}
    assert set(errors) == {url_timeout, url_error}
    assert "timed out" in errors[url_timeout]
    assert "500" in errors[url_error]


def test_incompatible_engine_compat_blocks_install(tmp_path: Path) -> None:
    breeze = b"incompatible-breeze"
    payload = _registry_payload(
        [
            _voice(
                "reg_future",
                breeze=breeze,
                breeze_url="https://cdn.test/reg_future.breeze",
            )
        ],
        engine_compat="breeze-tts-3",
    )
    download_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == REGISTRY_URL:
            return httpx.Response(200, json=payload)
        download_calls.append(url)
        return httpx.Response(200, content=breeze)

    voice_store = _voice_store(tmp_path)
    store = _make_store(
        tmp_path, voice_store, transport=httpx.MockTransport(handler)
    )

    async def scenario() -> dict[str, Any]:
        fetched = await store.fetch_registries([REGISTRY_URL])
        assert fetched["compatible"] is False
        assert fetched["sources"][0]["compatible"] is False
        assert fetched["voices"][0]["compatible"] is False
        installed = await store.install_voices(["reg_future"])
        await store.aclose()
        return installed

    result = asyncio.run(scenario())

    assert result["installed"] == []
    assert result["updated"] == []
    assert result["failed"] == [
        {
            "voice_id": "reg_future",
            "error": (
                "engine_compat mismatch: registry requires breeze-tts-3, "
                "current engine is breeze-tts-2"
            ),
        }
    ]
    assert download_calls == []
    assert not (voice_store.voices_dir / "reg_future.breeze").exists()


# ---------------------------------------------------------------------------
# T2 -- integrity, safety and conflict protection
# ---------------------------------------------------------------------------


def test_sha256_mismatch_blocks_install(tmp_path: Path) -> None:
    corrupt = b"corrupt-breeze-bytes"
    download_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == REGISTRY_URL:
            entry = _voice(
                "reg_sha",
                breeze=corrupt,
                breeze_url="https://cdn.test/reg_sha.breeze",
            )
            entry["breeze_sha256"] = "0" * 64
            return httpx.Response(200, json=_registry_payload([entry]))
        if url == "https://cdn.test/reg_sha.breeze":
            download_calls.append(url)
            return httpx.Response(200, content=corrupt)
        raise AssertionError(f"unexpected request: {url}")

    voice_store = _voice_store(tmp_path)
    store = _make_store(
        tmp_path, voice_store, transport=httpx.MockTransport(handler)
    )

    async def scenario() -> dict[str, Any]:
        await store.fetch_registries([REGISTRY_URL])
        result = await store.install_voices(["reg_sha"])
        await store.aclose()
        return result

    result = asyncio.run(scenario())

    assert result["installed"] == []
    assert result["updated"] == []
    assert result["failed"][0]["voice_id"] == "reg_sha"
    assert "sha256 mismatch" in result["failed"][0]["error"]
    assert len(download_calls) == MAX_DOWNLOAD_ATTEMPTS
    assert not (voice_store.voices_dir / "reg_sha.breeze").exists()
    assert voice_store.get_voice("reg_sha") is None


def test_unsafe_voice_id_is_rejected(tmp_path: Path) -> None:
    assert VoiceStore.is_safe_voice_id("../evil") is False
    assert VoiceStore.is_safe_voice_id("reg_safe") is True

    payload = _registry_payload([_voice("../evil"), _voice("reg_safe")])

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == REGISTRY_URL
        return httpx.Response(200, json=payload)

    voice_store = _voice_store(tmp_path)
    store = _make_store(
        tmp_path, voice_store, transport=httpx.MockTransport(handler)
    )

    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        fetched = await store.fetch_registries([REGISTRY_URL])
        result = await store.install_voices(["../evil"])
        await store.aclose()
        return fetched, result

    fetched, result = asyncio.run(scenario())

    # Path traversal ids are dropped while normalising the registry index.
    assert [entry["voice_id"] for entry in fetched["voices"]] == ["reg_safe"]
    assert result["failed"] == [
        {"voice_id": "../evil", "error": "Invalid voice_id"}
    ]
    assert not (voice_store.voices_dir / "evil.breeze").exists()


def test_custom_voice_conflict_is_skipped(tmp_path: Path) -> None:
    voice_id = "reg_custom_conflict"
    voice_store = _voice_store(tmp_path)
    voice_store.save_voice_metadata(voice_id, "用户自制", source="custom")
    breeze_path = voice_store.voices_dir / f"{voice_id}.breeze"
    breeze_path.write_bytes(b"user-breeze")
    download_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == REGISTRY_URL:
            return httpx.Response(
                200,
                json=_registry_payload(
                    [
                        _voice(
                            voice_id,
                            breeze=b"remote-breeze",
                            breeze_url=f"https://cdn.test/{voice_id}.breeze",
                        )
                    ]
                ),
            )
        download_calls.append(url)
        return httpx.Response(200, content=b"remote-breeze")

    store = _make_store(
        tmp_path, voice_store, transport=httpx.MockTransport(handler)
    )

    async def scenario() -> dict[str, Any]:
        await store.fetch_registries([REGISTRY_URL])
        result = await store.install_voices([voice_id])
        await store.aclose()
        return result

    result = asyncio.run(scenario())

    assert result["skipped"] == [voice_id]
    assert result["installed"] == []
    assert result["updated"] == []
    assert download_calls == []
    assert breeze_path.read_bytes() == b"user-breeze"
    entry = voice_store.get_voice(voice_id)
    assert entry is not None
    assert entry["name"] == "用户自制"
    assert entry["source"] == "custom"


def test_registry_upgrade_preserves_user_preferences(tmp_path: Path) -> None:
    voice_id = "reg_upgrade"
    old_breeze = b"old-breeze"
    new_breeze = b"new-breeze"
    voice_store = _voice_store(tmp_path)
    voice_store.save_voice_metadata(
        voice_id,
        "旧版音色",
        source="registry",
        registry_version="1.0.0",
        breeze_sha256=_sha256(old_breeze),
        favorite=True,
        default_cfg=3.2,
    )
    breeze_path = voice_store.voices_dir / f"{voice_id}.breeze"
    breeze_path.write_bytes(old_breeze)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == REGISTRY_URL:
            return httpx.Response(
                200,
                json=_registry_payload(
                    [
                        _voice(
                            voice_id,
                            version="2.0.0",
                            name="新版音色",
                            breeze=new_breeze,
                            breeze_url=f"https://cdn.test/{voice_id}.breeze",
                        )
                    ]
                ),
            )
        return httpx.Response(200, content=new_breeze)

    store = _make_store(
        tmp_path, voice_store, transport=httpx.MockTransport(handler)
    )

    async def scenario() -> dict[str, Any]:
        await store.fetch_registries([REGISTRY_URL])
        result = await store.install_voices([voice_id])
        await store.aclose()
        return result

    result = asyncio.run(scenario())

    assert result["updated"] == [voice_id]
    assert breeze_path.read_bytes() == new_breeze
    entry = voice_store.get_voice(voice_id)
    assert entry is not None
    assert entry["name"] == "新版音色"
    assert entry["registry_version"] == "2.0.0"
    assert entry["breeze_sha256"] == _sha256(new_breeze)
    # User preferences survive a registry upgrade.
    assert entry["favorite"] is True
    assert entry["default_cfg"] == 3.2


# ---------------------------------------------------------------------------
# T3 -- sample proxy and archive compatibility
# ---------------------------------------------------------------------------


class _FakeProvider(TtsProvider):
    provider_name = "fake"

    async def health(self) -> dict[str, Any]:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict[str, Any]]:
        return []

    async def synthesize_pcm(self, *args: Any, **kwargs: Any) -> bytes:
        raise NotImplementedError

    async def synthesize_design_pcm(self, *args: Any, **kwargs: Any) -> bytes:
        raise NotImplementedError

    async def register_voice(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise NotImplementedError


def _build_app(
    tmp_path: Path, *, registry_urls: list[str] | None = None
) -> tuple[Any, StudioConfig]:
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        studio_token="",
        voice_registry_urls=list(registry_urls or []),
    )
    app = create_app(
        config=config,
        provider=_FakeProvider(),
        start_worker=False,
        desktop_secret=DESKTOP_SECRET,
        config_path=tmp_path / "config.yaml",
    )
    return app, config


def test_sample_proxy_fetches_once_then_serves_cache(tmp_path: Path) -> None:
    sample = b"OggS-fake-sample-opus"
    sample_url = "https://cdn.test/samples/reg_sample.opus"
    entry = _voice(
        "reg_sample",
        breeze=b"breeze-bytes",
        breeze_url="https://cdn.test/reg_sample.breeze",
        sample=sample,
    )
    entry["sample_url"] = sample_url
    payload = _registry_payload([entry])
    calls = {"registry": 0, "sample": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == REGISTRY_URL:
            calls["registry"] += 1
            return httpx.Response(200, json=payload)
        if url == sample_url:
            calls["sample"] += 1
            return httpx.Response(200, content=sample)
        raise AssertionError(f"unexpected request: {url}")

    app, config = _build_app(tmp_path, registry_urls=[REGISTRY_URL])
    proxy_store = _make_store(
        config.resolved_data_dir(),
        app.state.voice_store,
        transport=httpx.MockTransport(handler),
    )
    app.state.registry_store = proxy_store

    try:
        with TestClient(app) as client:
            first = client.get(
                "/api/desktop/registry/voices/reg_sample/sample",
                headers=DESKTOP_HEADERS,
            )
            assert first.status_code == 200, first.text
            assert first.content == sample
            assert first.headers["content-type"].startswith("audio/ogg")
            assert "max-age=86400" in first.headers["cache-control"]

            second = client.get(
                "/api/desktop/registry/voices/reg_sample/sample",
                headers=DESKTOP_HEADERS,
            )
            assert second.status_code == 200
            assert second.content == sample

        assert calls == {"registry": 1, "sample": 1}
        assert proxy_store.cache_sample_path("reg_sample").read_bytes() == sample
    finally:
        asyncio.run(proxy_store.aclose())


def test_archive_batch_hides_voice_but_keeps_breeze(tmp_path: Path) -> None:
    app, _config = _build_app(tmp_path)
    voice_store: VoiceStore = app.state.voice_store
    voice_id = "char_archive_me"
    voice_store.save_voice_metadata(voice_id, "待归档音色", source="preset")
    breeze_path = voice_store.voices_dir / f"{voice_id}.breeze"
    breeze_path.write_bytes(b"archived-breeze")

    with TestClient(app) as client:
        archived = client.post(
            "/api/desktop/voices/archive-batch",
            headers=DESKTOP_HEADERS,
            json={"voiceIds": [voice_id], "archived": True},
        )
        assert archived.status_code == 200, archived.text
        assert archived.json() == {
            "updated": [voice_id],
            "count": 1,
            "archived": True,
        }
        # Red line A: archiving must never delete the .breeze file.
        assert breeze_path.is_file()

        default_list = client.get("/v1/voices")
        assert default_list.status_code == 200, default_list.text
        assert voice_id not in [
            voice["voice_id"] for voice in default_list.json()["voices"]
        ]

        with_archived = client.get("/v1/voices?include_archived=true")
        assert with_archived.status_code == 200, with_archived.text
        assert voice_id in [
            voice["voice_id"] for voice in with_archived.json()["voices"]
        ]

    assert breeze_path.is_file()
    merged = voice_store.merge_with_server_voices([], include_archived=True)
    assert voice_id in [voice.voice_id for voice in merged]
    assert voice_id not in [
        voice.voice_id for voice in voice_store.merge_with_server_voices([])
    ]


# ---------------------------------------------------------------------------
# T4 -- reload coordinator safety
# ---------------------------------------------------------------------------


class _RecordingWorker:
    def __init__(self, log: list[Any]) -> None:
        self.log = log

    def acquire_system_hold(self) -> None:
        self.log.append("acquire_system_hold")

    async def wait_slots_idle(self, timeout: float = 0.0) -> None:
        self.log.append(("wait_slots_idle", timeout))

    def release_system_hold(self) -> None:
        self.log.append("release_system_hold")


class _RecordingGate:
    def __init__(self, log: list[Any]) -> None:
        self.log = log

    async def wait_for_idle(self, timeout: float = 0.0) -> None:
        self.log.append(("gate_wait_for_idle", timeout))

    @asynccontextmanager
    async def hold(self):
        self.log.append("gate_hold_enter")
        try:
            yield
        finally:
            self.log.append("gate_hold_exit")


class _ManagedSupervisor:
    def __init__(self, log: list[Any]) -> None:
        self.log = log

    def status(self) -> dict[str, Any]:
        return {"managed": True, "mode": "managed"}

    def restart(self, *, wait: bool) -> None:
        self.log.append(("supervisor_restart", wait))

    def mark_voices_changed(self) -> None:
        self.log.append("mark_voices_changed")


class _UnmanagedSupervisor:
    def __init__(self, log: list[Any], mode: str) -> None:
        self.log = log
        self.mode = mode

    def status(self) -> dict[str, Any]:
        return {"managed": False, "mode": self.mode}

    def restart(self, *, wait: bool) -> None:
        self.log.append(("supervisor_restart", wait))

    def mark_voices_changed(self) -> None:
        self.log.append("mark_voices_changed")


class _RecordingProvider:
    def __init__(self, log: list[Any], voices: list[str]) -> None:
        self.log = log
        self.voices = voices

    async def list_voices(self) -> list[dict[str, Any]]:
        self.log.append("provider_list_voices")
        return [{"voice_id": voice_id} for voice_id in self.voices]


def test_graceful_restart_drains_before_restarting() -> None:
    log: list[Any] = []
    coordinator = EngineReloadCoordinator(
        supervisor=_ManagedSupervisor(log),
        worker=_RecordingWorker(log),
        gate=_RecordingGate(log),
        provider=_RecordingProvider(log, ["reg_a", "reg_b"]),
    )

    assert coordinator.can_auto_restart() is True
    result = asyncio.run(
        coordinator.graceful_restart(
            wait_ready=True,
            expected_voice_ids=["reg_a", "reg_b"],
            idle_timeout_sec=5.0,
        )
    )

    assert result["restarted"] is True
    assert result["loaded_voice_ids"] == ["reg_a", "reg_b"]
    assert result["missing_voice_ids"] == []

    labels = [item[0] if isinstance(item, tuple) else item for item in log]
    assert labels.index("acquire_system_hold") < labels.index("wait_slots_idle")
    assert labels.index("wait_slots_idle") < labels.index("gate_wait_for_idle")
    assert labels.index("gate_wait_for_idle") < labels.index("gate_hold_enter")
    assert labels.index("gate_hold_enter") < labels.index("supervisor_restart")
    assert labels.index("supervisor_restart") < labels.index("provider_list_voices")
    assert labels.index("supervisor_restart") < labels.index("release_system_hold")
    assert ("wait_slots_idle", 5.0) in log
    assert ("gate_wait_for_idle", 5.0) in log
    assert ("supervisor_restart", True) in log
    assert log[-1] == "release_system_hold"


@pytest.mark.parametrize("mode", [None, "external", "remote"])
def test_unmanaged_engine_never_restarts(mode: str | None) -> None:
    log: list[Any] = []
    supervisor = None if mode is None else _UnmanagedSupervisor(log, mode)
    coordinator = EngineReloadCoordinator(
        supervisor=supervisor,
        worker=_RecordingWorker(log),
        gate=_RecordingGate(log),
        provider=_RecordingProvider(log, ["reg_a"]),
    )

    assert coordinator.can_auto_restart() is False
    result = asyncio.run(
        coordinator.graceful_restart(
            wait_ready=True, expected_voice_ids=["reg_a"]
        )
    )

    assert result == {
        "restarted": False,
        "reason": "unmanaged_engine",
        "loaded_voice_ids": [],
        "missing_voice_ids": ["reg_a"],
    }
    labels = [item[0] if isinstance(item, tuple) else item for item in log]
    assert "supervisor_restart" not in labels
    assert "acquire_system_hold" not in labels
    if mode is None:
        assert log == []
    else:
        assert log == ["mark_voices_changed"]
