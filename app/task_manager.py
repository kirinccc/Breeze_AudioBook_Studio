"""Lightweight in-memory async task manager for desktop actions."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any

TASK_KINDS = (
    "batch_regen",
    "cast_regen_all",
    "bake_voices",
    "export_audio",
    "import_voice_pack",
    "registry_install",
)
TASK_STATUSES = ("queued", "running", "completed", "failed", "cancelled")

_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


class TaskCancelledError(Exception):
    """Raised cooperatively when a task has been cancelled."""


class TaskContext:
    """Progress/cancellation handle passed to a task runner."""

    def __init__(
        self,
        task_id: str,
        *,
        record: dict[str, Any] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        self.task_id = task_id
        self.current = int(record.get("current", 0)) if record else 0
        self.total = int(record.get("total", 0)) if record else 0
        self.message = str(record.get("message", "")) if record else ""
        self.progress = float(record.get("progress", 0.0)) if record else 0.0
        self.updated_at = (
            float(record.get("updated_at", time.time())) if record else time.time()
        )
        self._record = record
        self._cancel_event = cancel_event

    def is_cancelled(self) -> bool:
        return bool(self._cancel_event and self._cancel_event.is_set())

    def check_cancelled(self) -> None:
        if self.is_cancelled():
            raise TaskCancelledError(f"task {self.task_id} was cancelled")

    def update(
        self,
        *,
        current: int | None = None,
        total: int | None = None,
        message: str | None = None,
    ) -> None:
        if current is not None:
            self.current = int(current)
        if total is not None:
            self.total = int(total)
        if message is not None:
            self.message = str(message)
        self.progress = (
            min(1.0, max(0.0, self.current / self.total))
            if self.total > 0
            else 0.0
        )
        self.updated_at = time.time()
        if self._record is not None:
            self._record.update(
                current=self.current,
                total=self.total,
                message=self.message,
                progress=self.progress,
                updated_at=self.updated_at,
            )


class DesktopTaskManager:
    """Runs background coroutines and keeps a bounded in-memory history."""

    def __init__(self, *, worker: Any = None, max_history: int = 100) -> None:
        self._worker = worker
        self._max_history = max(0, int(max_history))
        self._tasks: dict[str, dict[str, Any]] = {}
        self._async_tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._inference_lock: asyncio.Lock | None = None
        self._inference_lock_loop: asyncio.AbstractEventLoop | None = None

    def submit(
        self,
        kind: str,
        runner: Callable[[TaskContext], Awaitable[Any]],
        *,
        exclusive_inference: bool = False,
        total: int = 0,
        message: str = "",
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        norm_key = (dedupe_key or "").strip()
        if norm_key:
            for record in self._tasks.values():
                if (
                    record.get("dedupe_key") == norm_key
                    and record.get("status") in {"queued", "running"}
                ):
                    return dict(record)
        loop = asyncio.get_running_loop()
        task_id = f"task_{int(time.time())}_{secrets.token_hex(4)}"
        while task_id in self._tasks:
            task_id = f"task_{int(time.time())}_{secrets.token_hex(4)}"
        now = time.time()
        record: dict[str, Any] = {
            "task_id": task_id,
            "kind": kind,
            "status": "queued",
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "finished_at": None,
            "progress": 0.0,
            "current": 0,
            "total": max(0, int(total)),
            "message": str(message),
            "exclusive_inference": bool(exclusive_inference),
            "error": None,
            "result": None,
            "dedupe_key": norm_key or None,
        }
        cancel_event = asyncio.Event()
        ctx = TaskContext(task_id, record=record, cancel_event=cancel_event)
        self._tasks[task_id] = record
        self._cancel_events[task_id] = cancel_event
        self._trim_history()
        self._async_tasks[task_id] = loop.create_task(
            self._run(record, ctx, runner)
        )
        return dict(record)

    def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        tasks = list(self._tasks.values())
        tasks.reverse()
        return [dict(task) for task in tasks[: max(0, int(limit))]]

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        record = self._tasks.get(task_id)
        return dict(record) if record is not None else None

    def cancel_task(self, task_id: str) -> dict[str, Any] | None:
        record = self._tasks.get(task_id)
        if record is None:
            return None
        if record["status"] not in _TERMINAL_STATUSES:
            event = self._cancel_events.get(task_id)
            if event is not None:
                event.set()
            if record["status"] == "queued":
                now = time.time()
                record["status"] = "cancelled"
                record["updated_at"] = now
                record["finished_at"] = now
        return dict(record)

    async def shutdown(self) -> None:
        active = [
            (task_id, task)
            for task_id, task in self._async_tasks.items()
            if not task.done()
        ]
        for event in self._cancel_events.values():
            event.set()
        for task_id, task in active:
            record = self._tasks.get(task_id)
            if record is not None:
                self._mark_cancelled(record)
                self._finish(record)
            task.cancel()
        if active:
            await asyncio.gather(
                *(task for _, task in active), return_exceptions=True
            )
            for task_id, _ in active:
                self._async_tasks.pop(task_id, None)
                self._cancel_events.pop(task_id, None)
            self._trim_history()

    # -- internals ------------------------------------------------------
    def _inference_lock_for_loop(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._inference_lock is None or self._inference_lock_loop is not loop:
            self._inference_lock = asyncio.Lock()
            self._inference_lock_loop = loop
        return self._inference_lock

    async def _run(
        self,
        record: dict[str, Any],
        ctx: TaskContext,
        runner: Callable[[TaskContext], Awaitable[Any]],
    ) -> None:
        try:
            if record["exclusive_inference"]:
                async with self._inference_lock_for_loop():
                    if ctx.is_cancelled():
                        self._mark_cancelled(record)
                        return
                    worker = self._worker
                    if worker is not None:
                        worker.acquire_system_hold()
                    try:
                        if worker is not None:
                            await worker.wait_slots_idle(timeout=30.0)
                        self._start(record)
                        await self._execute(record, ctx, runner)
                    finally:
                        if worker is not None:
                            worker.release_system_hold()
            else:
                if ctx.is_cancelled():
                    self._mark_cancelled(record)
                    return
                self._start(record)
                await self._execute(record, ctx, runner)
        except (TaskCancelledError, asyncio.CancelledError):
            self._mark_cancelled(record)
        except Exception as exc:  # defensive; runner errors are handled below
            self._mark_failed(record, exc)
        finally:
            self._finish(record)
            self._async_tasks.pop(record["task_id"], None)
            self._cancel_events.pop(record["task_id"], None)
            self._trim_history()

    async def _execute(
        self,
        record: dict[str, Any],
        ctx: TaskContext,
        runner: Callable[[TaskContext], Awaitable[Any]],
    ) -> None:
        try:
            result = await runner(ctx)
        except (TaskCancelledError, asyncio.CancelledError):
            self._mark_cancelled(record)
        except Exception as exc:
            self._mark_failed(record, exc)
        else:
            self._mark_completed(record, result)

    def _start(self, record: dict[str, Any]) -> None:
        now = time.time()
        record["status"] = "running"
        record["started_at"] = now
        record["updated_at"] = now

    def _mark_completed(self, record: dict[str, Any], result: Any) -> None:
        if record["status"] in _TERMINAL_STATUSES:
            return
        record["status"] = "completed"
        record["result"] = result
        record["progress"] = 1.0

    def _mark_failed(self, record: dict[str, Any], exc: BaseException) -> None:
        if record["status"] in _TERMINAL_STATUSES:
            return
        record["status"] = "failed"
        record["error"] = str(exc)

    def _mark_cancelled(self, record: dict[str, Any]) -> None:
        if record["status"] not in _TERMINAL_STATUSES:
            record["status"] = "cancelled"

    def _finish(self, record: dict[str, Any]) -> None:
        now = time.time()
        record["updated_at"] = now
        if record["status"] in _TERMINAL_STATUSES and record["finished_at"] is None:
            record["finished_at"] = now

    def _trim_history(self) -> None:
        terminal = [
            task_id
            for task_id, record in self._tasks.items()
            if record["status"] in _TERMINAL_STATUSES
        ]
        excess = len(terminal) - self._max_history
        for task_id in terminal[: max(0, excess)]:
            self._tasks.pop(task_id, None)


__all__ = [
    "DesktopTaskManager",
    "TASK_KINDS",
    "TASK_STATUSES",
    "TaskCancelledError",
    "TaskContext",
]
