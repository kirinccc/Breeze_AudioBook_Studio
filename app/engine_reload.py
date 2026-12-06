"""Unified engine restart coordinator.

Every automatic reload of ``breeze-server`` goes through
:class:`EngineReloadCoordinator` so batch inference and realtime synthesis are
both drained before the process is restarted.  The coordinator deliberately
works with duck-typed collaborators so tests can inject light fakes.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import Mapping, Sequence
from typing import Any, AsyncIterator

REALTIME_POLL_ATTEMPTS = 3
REALTIME_POLL_INTERVAL_SEC = 0.5


def _voice_ids(listing: Any) -> set[str]:
    """Extract voice ids from a provider listing of dicts or bare ids."""
    if isinstance(listing, Mapping):
        for key in ("voices", "data", "items"):
            nested = listing.get(key)
            if isinstance(nested, (list, tuple)):
                listing = nested
                break
        else:
            listing = [listing]
    if not isinstance(listing, (list, tuple)):
        return set()

    ids: set[str] = set()
    for item in listing:
        if isinstance(item, Mapping):
            for key in ("voice_id", "id", "name"):
                value = str(item.get(key) or "").strip()
                if value:
                    ids.add(value)
                    break
        else:
            value = str(item or "").strip()
            if value:
                ids.add(value)
    return ids


@contextlib.asynccontextmanager
async def _gate_hold(gate: Any) -> AsyncIterator[None]:
    """Acquire the realtime gate lock when the gate exposes ``hold()``."""
    hold = getattr(gate, "hold", None)
    if not callable(hold):
        yield
        return
    context = hold()
    if hasattr(context, "__aenter__"):
        async with context:
            yield
    else:  # pragma: no cover - defensive for synchronous context managers
        with context:
            yield


class EngineReloadCoordinator:
    """Serialize engine restarts around batch and realtime inference."""

    def __init__(
        self,
        supervisor: Any = None,
        worker: Any = None,
        gate: Any = None,
        provider: Any = None,
    ) -> None:
        self.supervisor = supervisor
        self.worker = worker
        self.gate = gate
        self.provider = provider
        self._lock = asyncio.Lock()

    def can_auto_restart(self) -> bool:
        """Return whether the engine is locally managed and restartable."""
        if self.supervisor is None:
            return False
        try:
            status = self.supervisor.status()
        except Exception:  # noqa: BLE001 - a broken status must degrade safely
            return False
        if not isinstance(status, Mapping):
            return False
        return bool(status.get("managed"))

    async def graceful_restart(
        self,
        *,
        wait_ready: bool = True,
        expected_voice_ids: Sequence[str] = (),
        idle_timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        """Restart the engine after draining inference, optionally verifies voices."""
        expected = list(
            dict.fromkeys(
                str(voice_id).strip()
                for voice_id in expected_voice_ids or ()
                if str(voice_id).strip()
            )
        )

        async with self._lock:
            if not self.can_auto_restart():
                if self.supervisor is not None:
                    self.supervisor.mark_voices_changed()
                return {
                    "restarted": False,
                    "reason": "unmanaged_engine",
                    "loaded_voice_ids": [],
                    "missing_voice_ids": list(expected_voice_ids),
                }

            worker = self.worker
            if worker is not None:
                worker.acquire_system_hold()
            try:
                if worker is not None:
                    wait_slots_idle = getattr(worker, "wait_slots_idle", None)
                    if callable(wait_slots_idle):
                        await wait_slots_idle(timeout=idle_timeout_sec)

                gate = self.gate
                if gate is not None:
                    wait_for_idle = getattr(gate, "wait_for_idle", None)
                    if callable(wait_for_idle):
                        maybe_awaitable = wait_for_idle(timeout=idle_timeout_sec)
                        if inspect.isawaitable(maybe_awaitable):
                            await maybe_awaitable

                async with _gate_hold(gate):
                    await asyncio.to_thread(
                        self.supervisor.restart, wait=wait_ready
                    )
                    loaded, missing = await self._verify_voices(
                        expected, wait_ready=wait_ready
                    )
            finally:
                if worker is not None:
                    worker.release_system_hold()

            return {
                "restarted": True,
                "loaded_voice_ids": loaded,
                "missing_voice_ids": missing,
            }

    async def _verify_voices(
        self, expected: list[str], *, wait_ready: bool
    ) -> tuple[list[str], list[str]]:
        if not wait_ready or not expected or self.provider is None:
            return [], []

        loaded: list[str] = []
        missing: list[str] = list(expected)
        for attempt in range(REALTIME_POLL_ATTEMPTS):
            try:
                listing = await self.provider.list_voices()
            except Exception:  # noqa: BLE001 - retried below
                listing = None
            available = _voice_ids(listing)
            loaded = [voice_id for voice_id in expected if voice_id in available]
            missing = [voice_id for voice_id in expected if voice_id not in available]
            if not missing:
                break
            if attempt + 1 < REALTIME_POLL_ATTEMPTS:
                await asyncio.sleep(REALTIME_POLL_INTERVAL_SEC)
        return loaded, missing


__all__ = [
    "EngineReloadCoordinator",
    "REALTIME_POLL_ATTEMPTS",
    "REALTIME_POLL_INTERVAL_SEC",
]
