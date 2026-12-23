"""Async chapter worker: direct -> split -> synthesise -> manifest.

The worker is deliberately restart-safe.  ``plan.json`` and
``segment_results.json`` are written atomically, so killing the process halfway
through a chapter only loses the segment that was in flight.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import time
from collections.abc import Callable, Sequence
from typing import Any

from ..config import StudioConfig
from ..providers.breeze_cpp import select_cfg_scale
from ..schemas import ManifestSegment
from ..store.cast_store import CastStore
from .audio_post import (
    SAMPLE_RATE,
    decode_audio_to_pcm,
    ogg_opus_duration_ms,
    pcm_duration_ms,
    postprocess_pcm_to_opus,
    preprocess_pcm_in_memory,
    strip_wav_header_if_needed,
)
from .director import ChapterDirector, rank_voices_for_character
from .quality_gate import (
    count_effective_chars,
    evaluate_asr_quality,
    evaluate_speech_speed,
    should_run_asr_check,
)
from .splitter import (
    OFFICIAL_VOCAL_TAGS,
    PlannedSegment,
    sanitize_vocal_tag,
    split_directed_spans,
)

logger = logging.getLogger("breeze_studio.worker")

_QUALITY_RANK = {"ok": 0, "warn_asr": 1, "warn_speed": 2, "failed": 3}

_SEGMENT_ALIASES = {
    "segment_id": "segmentId",
    "paragraph_index": "paragraphIndex",
    "segment_index": "segmentIndex",
    "is_last_in_paragraph": "isLastInParagraph",
    "char_offset_in_paragraph": "charOffsetInParagraph",
    "char_length": "charLength",
    "tts_text": "ttsText",
    "is_dialogue": "isDialogue",
    "emotion_level": "emotionLevel",
    "voice_id": "voiceId",
    "voice_name": "voiceName",
    "vocal_tag": "vocalTag",
    "audio_file": "audioFile",
    "duration_ms": "durationMs",
    "pause_after_ms": "pauseAfterMs",
    "quality_flag": "qualityFlag",
    "quality_note": "qualityNote",
}


class _ImmediateGate:
    """Fallback gate used when the caller does not provide one."""

    async def wait_for_idle(self, timeout: float | None = None) -> bool:
        return True


class _SlotBudget:
    """Non-head-of-line-blocking weighted slot budget.

    A plain semaphore cannot model Breeze's 2-slot rule for expressive
    synthesis: dialogue requests need two slots while narration needs one.
    Waiters are admitted whenever their full weight fits, so light requests do
    not have to queue behind a heavy request that arrived earlier.  Heavy
    requests would then be starved by a steady stream of light ones, hence the
    bounded bypass: once ``max_bypass`` light requests have slipped past a
    waiting heavy request, light requests wait until the heavy one is admitted.
    ``_used`` is clamped to ``capacity`` for callers asking for more slots.
    """

    def __init__(self, capacity: int, max_bypass: int = 3) -> None:
        self.capacity = max(1, int(capacity))
        self.max_bypass = max(1, int(max_bypass))
        self._used = 0
        self._cond = asyncio.Condition()
        self._heavy_waiters = 0
        self._bypass_count = 0

    @contextlib.asynccontextmanager
    async def acquire(self, cost: int = 1):
        need = max(1, min(int(cost), self.capacity))
        is_heavy = need > 1
        async with self._cond:
            if is_heavy:
                self._heavy_waiters += 1
            try:
                while True:
                    can_fit = (self._used + need) <= self.capacity
                    bypass = (
                        not is_heavy
                        and self._heavy_waiters > 0
                        and self._bypass_count >= self.max_bypass
                    )
                    if can_fit and not bypass:
                        self._used += need
                        if is_heavy:
                            self._bypass_count = 0
                        elif self._heavy_waiters > 0:
                            self._bypass_count += 1
                        break
                    await self._cond.wait()
            finally:
                if is_heavy:
                    self._heavy_waiters = max(0, self._heavy_waiters - 1)
                    if self._heavy_waiters == 0:
                        self._bypass_count = 0
        try:
            yield
        finally:
            async with self._cond:
                self._used = max(0, self._used - need)
                self._cond.notify_all()


def _order_pending_segments(
    pending: Sequence[ManifestSegment],
    cost_fn: Callable[[ManifestSegment], int],
    capacity: int,
) -> list[ManifestSegment]:
    """Order pending segments as capacity-aligned longest-processing-time rounds.

    Each round fills the GPU with up to ``capacity // 2`` two-slot (dialogue)
    segments, then tops the remaining slots up with one-slot narration so the
    heavy requests and the light ones overlap instead of blocking each other.
    """
    if capacity < 2:
        return sorted(pending, key=lambda segment: len(segment.ttsText), reverse=True)
    heavy = sorted(
        (segment for segment in pending if cost_fn(segment) >= 2),
        key=lambda segment: len(segment.ttsText),
        reverse=True,
    )
    light = sorted(
        (segment for segment in pending if cost_fn(segment) < 2),
        key=lambda segment: len(segment.ttsText),
        reverse=True,
    )
    ordered: list[ManifestSegment] = []
    while heavy:
        used = 0
        while heavy and used + 2 <= capacity:
            ordered.append(heavy.pop(0))
            used += 2
        while light and used < capacity:
            ordered.append(light.pop(0))
            used += 1
    ordered.extend(light)
    return ordered


def _speed_deviation(tts_text: str, duration_ms: int) -> float:
    """Distance of a candidate from the accepted speech-speed window.

    Short utterances are compared in seconds of duration, longer ones in
    characters per second after subtracting the official-vocal-tag breathing
    bonus.  ``0.0`` means the candidate already sits inside the window.
    """
    if duration_ms <= 0:
        return float("inf")
    effective_chars, tag_count = count_effective_chars(tts_text)
    duration_sec = duration_ms / 1000.0
    tag_bonus_sec = tag_count * 0.6
    if effective_chars < 6:
        min_sec = 0.15
        max_sec = 3.5 + tag_bonus_sec
        if duration_sec < min_sec:
            return min_sec - duration_sec
        if duration_sec > max_sec:
            return duration_sec - max_sec
        return 0.0
    speech_sec = max(0.15, duration_sec - tag_bonus_sec)
    cps = effective_chars / speech_sec
    max_cps = 9.2 if effective_chars <= 12 else 7.5
    if cps < 2.0:
        return 2.0 - cps
    if cps > max_cps:
        return cps - max_cps
    return 0.0


def planned_segment_to_dict(segment: PlannedSegment) -> dict[str, Any]:
    """Serialise a planned segment using the Stage 2 camelCase contract."""
    return {
        "segmentId": segment.segment_id,
        "paragraphIndex": segment.paragraph_index,
        "segmentIndex": segment.segment_index,
        "isLastInParagraph": segment.is_last_in_paragraph,
        "charOffsetInParagraph": segment.char_offset_in_paragraph,
        "charLength": segment.char_length,
        "text": segment.text,
        "ttsText": segment.tts_text,
        "isDialogue": segment.is_dialogue,
        "speaker": segment.speaker,
        "voiceId": segment.voice_id,
        "voiceName": segment.voice_name,
        "emotion": segment.emotion,
        "emotionLevel": str(getattr(segment, "emotion_level", "") or ""),
        "vocalTag": segment.vocal_tag,
        "seed": int(segment.seed),
        "audioFile": segment.audio_file or f"{segment.segment_id}.opus",
        "durationMs": int(segment.duration_ms),
        "pauseAfterMs": int(segment.pause_after_ms),
        "qualityFlag": segment.quality_flag,
        "qualityNote": segment.quality_note,
    }


def _coerce_segment(item: Any, index: int) -> ManifestSegment:
    """Build a :class:`ManifestSegment` tolerating snake_case plan files."""
    if not isinstance(item, dict):
        raise ValueError(f"Invalid plan segment at index {index}: {item!r}")
    data = dict(item)
    for snake, camel in _SEGMENT_ALIASES.items():
        if snake in data and camel not in data:
            data[camel] = data[snake]
    data.setdefault("segmentId", f"seg_{index:03d}")
    return ManifestSegment(**data)



def _is_locked_cast_entry(entry: Any) -> bool:
    """Whether a raw source cast entry carries a user lock."""
    if isinstance(entry, dict):
        return bool(entry.get("lockedByUser") or entry.get("locked_by_user"))
    return bool(
        getattr(entry, "lockedByUser", False)
        or getattr(entry, "locked_by_user", False)
    )


class StudioWorker:
    """Single-consumer background worker over :class:`PackStore` chapters."""

    def __init__(
        self,
        pack_store: Any,
        provider: Any,
        voice_store: Any = None,
        priority_gate: Any = None,
        config: StudioConfig | None = None,
        *,
        cast_store: CastStore | None = None,
        asr_transcriber: Callable[[Any], str] | None = None,
        supervisor: Any = None,
        registry_store: Any = None,
        engine_reloader: Any = None,
    ) -> None:
        self.pack_store = pack_store
        self.provider = provider
        self.voice_store = voice_store
        self.priority_gate = priority_gate or _ImmediateGate()
        self.config = config or StudioConfig()
        self.supervisor = supervisor
        self.registry_store = registry_store
        self.engine_reloader = engine_reloader
        self.cast_store = (
            cast_store if cast_store is not None else CastStore(pack_store.data_dir)
        )
        self._asr_transcriber = asr_transcriber
        self.asr_transcriber = asr_transcriber
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._prefetch_task: asyncio.Task[None] | None = None
        self._plan_lock = asyncio.Lock()
        self._stopping = False
        self._user_paused = False
        self._system_holds = 0
        self._unpaused_event = asyncio.Event()
        self._unpaused_event.set()
        self._slots_idle_event = asyncio.Event()
        self._slots_idle_event.set()
        self._active_chapter: dict[str, Any] | None = None
        self._active_slots: int = 0
        # (char_count, wall_sec, audio_sec) per synthesised segment.
        self._metric_samples: collections.deque[tuple[int, float, float]] = (
            collections.deque(maxlen=60)
        )

    # -- queue controls -------------------------------------------------
    @property
    def active_slots(self) -> int:
        return self._active_slots

    @property
    def is_paused(self) -> bool:
        return self._user_paused or self._system_holds > 0

    @property
    def is_user_paused(self) -> bool:
        return self._user_paused

    @property
    def is_system_held(self) -> bool:
        return self._system_holds > 0

    def pause(self) -> None:
        self._user_paused = True

    def resume(self) -> None:
        self._user_paused = False
        if not self.is_paused:
            self._wake.set()
            self._unpaused_event.set()

    def acquire_system_hold(self) -> None:
        self._system_holds += 1

    def release_system_hold(self) -> None:
        self._system_holds = max(0, self._system_holds - 1)
        if not self.is_paused:
            self._wake.set()
            self._unpaused_event.set()

    async def wait_slots_idle(self, timeout: float = 30.0) -> bool:
        """Wait until no synthesis slot is active, or ``timeout`` elapses."""
        if self._active_slots <= 0:
            return True
        deadline = time.monotonic() + max(0.0, float(timeout))
        while self._active_slots > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._slots_idle_event.clear()
            # Re-check after clear so a decrement racing with us is not lost.
            if self._active_slots <= 0:
                return True
            try:
                await asyncio.wait_for(
                    self._slots_idle_event.wait(), timeout=min(remaining, 2.0)
                )
            except asyncio.TimeoutError:
                continue
        return True

    async def _wait_until_unpaused(self) -> None:
        """Block cooperatively while a user pause or system hold is active."""
        while self.is_paused and not self._stopping:
            self._unpaused_event.clear()
            # Re-check after clear so a resume racing with us is not lost.
            if not self.is_paused:
                return
            try:
                await asyncio.wait_for(self._unpaused_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                continue

    # -- metrics --------------------------------------------------------
    def get_metrics(self) -> dict[str, Any]:
        """Aggregate recent synthesis throughput plus live queue state."""
        samples = list(self._metric_samples)
        total_chars = sum(sample[0] for sample in samples)
        total_wall = sum(sample[1] for sample in samples)
        total_audio = sum(sample[2] for sample in samples)
        chars_per_sec = (
            round(total_chars / total_wall, 2) if total_wall > 0 else 0.0
        )
        speed_x = round(total_audio / total_wall, 2) if total_wall > 0 else 0.0
        rtf = round(total_wall / total_audio, 3) if total_audio > 0 else 0.0
        avg_seg_wall = total_wall / len(samples) if samples else 0.0
        eta_sec: float | None = None
        if self._active_chapter is not None and avg_seg_wall > 0:
            completed = int(self._active_chapter.get("completedSegments") or 0)
            total = int(self._active_chapter.get("totalSegments") or 0)
            remaining = max(total - completed, 0)
            eta_sec = (
                remaining
                / max(1, int(self.config.tts_parallel_slots))
                * avg_seg_wall
            )
        return {
            "paused": self.is_paused,
            "user_paused": self._user_paused,
            "system_held": self._system_holds > 0,
            "active_slots": self._active_slots,
            "max_slots": max(1, int(self.config.tts_parallel_slots)),
            "chars_per_sec": chars_per_sec,
            "speed_x": speed_x,
            "rtf": rtf,
            "eta_sec": round(eta_sec, 1) if eta_sec is not None else None,
            "active_chapter": (
                dict(self._active_chapter) if self._active_chapter else None
            ),
            "queue": self.pack_store.queue_counts(),
        }

    # -- lifecycle ------------------------------------------------------
    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        requeued = self._requeue_unfinished()
        if requeued:
            logger.info("Requeued %s unfinished chapter(s) after restart", requeued)
        self._task = asyncio.create_task(self._run(), name="studio-worker")

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        self._unpaused_event.set()
        self._slots_idle_event.set()
        task, self._task = self._task, None
        prefetch, self._prefetch_task = self._prefetch_task, None
        pending_tasks = [item for item in (task, prefetch) if item is not None]
        for item in pending_tasks:
            item.cancel()
        for item in pending_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await item

    def notify(self) -> None:
        self._wake.set()

    def _requeue_unfinished(self) -> int:
        rows = self.pack_store.list_unfinished_chapters()
        for row in rows:
            self.pack_store.update_chapter_progress(
                row["book_hash"], row["content_digest"], status="pending"
            )
        return len(rows)

    async def _run(self) -> None:
        while not self._stopping:
            if self.is_paused:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
                continue
            if (
                self.supervisor is not None
                and str(getattr(self.supervisor, "state", "") or "").lower()
                == "starting"
            ):
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
                continue
            row = self.pack_store.get_next_pending_chapter()
            if row is None:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                await self.process_chapter(row["book_hash"], row["content_digest"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the loop alive on per-chapter errors
                logger.exception("Chapter %s failed", row["content_digest"])
                self.pack_store.mark_chapter_failed(
                    row["book_hash"], row["content_digest"], str(exc)
                )

    # -- chapter pipeline ----------------------------------------------
    async def process_chapter(self, book_hash: str, content_digest: str) -> None:
        """Direct, synthesise and publish one chapter (awaitable in tests)."""
        self._active_chapter = {
            "bookHash": book_hash,
            "contentDigest": content_digest,
            "chapterTitle": "",
            "chapterIndex": 0,
            "status": "directing",
            "completedSegments": 0,
            "totalSegments": 0,
            "startedAt": time.time(),
        }
        try:
            chapter_start_ts = time.monotonic()
            chapter_stats = {"retries": 0, "skipped_encodes": 0}
            source = self.pack_store.load_source(book_hash, content_digest)
            if source is None:
                raise ValueError(f"Missing source.json for {content_digest}")
            if self._active_chapter is not None:
                self._active_chapter["chapterTitle"] = str(
                    source.get("chapterTitle") or ""
                )
                self._active_chapter["chapterIndex"] = int(
                    source.get("chapterIndex") or 0
                )
            self.pack_store.update_chapter_progress(
                book_hash, content_digest, status="directing", error_message=""
            )

            plan = self.pack_store.load_plan(book_hash, content_digest)
            items: Any = plan.get("segments") if isinstance(plan, dict) else plan
            prefetch_hit = isinstance(items, list) and bool(items)
            if not prefetch_hit:
                async with self._plan_lock:
                    plan = self.pack_store.load_plan(book_hash, content_digest)
                    items = plan.get("segments") if isinstance(plan, dict) else plan
                    if not isinstance(items, list) or not items:
                        plan = await self._build_plan(source)
                        self.pack_store.save_plan(book_hash, content_digest, plan)
                        items = plan.get("segments") or []

            segments = [
                _coerce_segment(item, index) for index, item in enumerate(items)
            ]
            total = len(segments)
            if self._active_chapter is not None:
                self._active_chapter["status"] = "synthesizing"
                self._active_chapter["totalSegments"] = total
            self.pack_store.update_chapter_progress(
                book_hash, content_digest, status="synthesizing", total_segments=total
            )
            if (
                int(getattr(self.config, "director_prefetch_chapters", 1) or 0) > 0
                and str(getattr(self.config, "llm_base_url", "") or "").strip()
                and not self.is_paused
                and not self._stopping
            ):
                self._schedule_prefetch(book_hash, content_digest)

            results = self.pack_store.load_segment_results(book_hash, content_digest)
            completed = 0
            pending: list[ManifestSegment] = []
            for segment in segments:
                path = self.pack_store.segment_path(
                    book_hash, content_digest, segment.segmentId
                )
                cached = results.get(segment.segmentId)
                if cached and path.is_file() and path.stat().st_size > 0:
                    completed += 1
                    continue
                pending.append(segment)

            if self._active_chapter is not None:
                self._active_chapter["completedSegments"] = completed

            if pending:
                # A plan can reference on-demand registry voices (built live, via
                # prefetch or resumed from disk).  Install and load them before
                # any synthesis slot is taken so the chapter runs on one engine
                # generation and a failed voice degrades instead of aborting.
                await self._ensure_chapter_voices_ready(
                    book_hash, content_digest, plan, segments
                )

            dirty_since_flush = 0
            last_flush_ts = time.monotonic()
            flush_interval = max(
                1, int(getattr(self.config, "segment_flush_interval", 5) or 5)
            )

            if pending:
                capacity = max(
                    1, int(getattr(self.config, "tts_parallel_slots", 1) or 1)
                )
                slot_budget = _SlotBudget(capacity)
                # Extra in-flight segments let FFmpeg postprocessing and the disk
                # write overlap the next GPU synthesis even at capacity == 1.
                in_flight_sem = asyncio.Semaphore(capacity + 2)
                io_lock = asyncio.Lock()
                flush_lock = asyncio.Lock()

                async def _flush_progress() -> None:
                    nonlocal dirty_since_flush, last_flush_ts
                    async with flush_lock:
                        async with io_lock:
                            if dirty_since_flush <= 0:
                                return
                            snapshot = dict(results)
                            done_count = completed
                            dirty_since_flush = 0
                            last_flush_ts = time.monotonic()
                        await asyncio.to_thread(
                            self.pack_store.save_segment_results,
                            book_hash,
                            content_digest,
                            snapshot,
                        )
                        await asyncio.to_thread(
                            self.pack_store.update_chapter_progress,
                            book_hash,
                            content_digest,
                            completed_segments=done_count,
                            total_segments=total,
                            progress=self._progress(done_count, total),
                        )

                async def _run_one(segment: ManifestSegment) -> None:
                    nonlocal completed, dirty_since_flush
                    await self._wait_until_unpaused()
                    if self._stopping:
                        raise asyncio.CancelledError()
                    async with in_flight_sem:
                        await self._wait_until_unpaused()
                        if self._stopping:
                            raise asyncio.CancelledError()
                        result = await self._synthesize_segment(
                            segment, slot_budget=slot_budget, stats=chapter_stats
                        )
                        opus = result.pop("opus")
                        await asyncio.to_thread(
                            self.pack_store.write_segment,
                            book_hash,
                            content_digest,
                            segment.segmentId,
                            opus,
                        )
                        async with io_lock:
                            results[segment.segmentId] = result
                            completed += 1
                            dirty_since_flush += 1
                            if self._active_chapter is not None:
                                self._active_chapter["completedSegments"] = completed
                            should_flush = (
                                dirty_since_flush >= flush_interval
                                or (time.monotonic() - last_flush_ts) >= 2.0
                            )
                        if should_flush:
                            await _flush_progress()

                ordered_pending = _order_pending_segments(
                    pending, self._segment_slot_cost, capacity
                )
                tasks = [
                    asyncio.create_task(
                        _run_one(segment), name=f"segment-{segment.segmentId}"
                    )
                    for segment in ordered_pending
                ]
                try:
                    await asyncio.gather(*tasks)
                except BaseException:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    if dirty_since_flush > 0:
                        await asyncio.shield(_flush_progress())
                    raise
                if dirty_since_flush > 0:
                    await asyncio.shield(_flush_progress())
            else:
                # Cached-resume chapters never synthesise, so persist their final
                # progress here; synthesised chapters are covered by the flush.
                self.pack_store.update_chapter_progress(
                    book_hash,
                    content_digest,
                    completed_segments=completed,
                    total_segments=total,
                    progress=self._progress(completed, total),
                )
            director_mode = (
                str(plan.get("directorMode") or "") if isinstance(plan, dict) else ""
            )
            await asyncio.to_thread(
                self._publish_manifest,
                book_hash,
                content_digest,
                source,
                segments,
                results,
                director_mode=director_mode,
            )

            cfg1 = sum(1 for seg in segments if self._segment_slot_cost(seg) == 1)
            cfg2 = len(segments) - cfg1
            audio_s = (
                sum(
                    int((results.get(seg.segmentId) or {}).get("durationMs") or 0)
                    for seg in segments
                )
                / 1000.0
            )
            wall_s = max(0.001, time.monotonic() - chapter_start_ts)
            rtf = audio_s / wall_s
            logger.info(
                "Chapter ready: digest=%s segments=%d cfg1=%d cfg2=%d retries=%d "
                "skipped_encodes=%d prefetch_hit=%s audio_s=%.1f wall_s=%.1f rtf=%.2fx",
                content_digest,
                total,
                cfg1,
                cfg2,
                chapter_stats["retries"],
                chapter_stats["skipped_encodes"],
                prefetch_hit,
                audio_s,
                wall_s,
                rtf,
            )
        finally:
            self._active_chapter = None

    # -- on-demand registry voices --------------------------------------
    def _registry_voice_index(self) -> dict[str, dict[str, Any]]:
        """Return the currently loaded registry index keyed by voice id."""
        entries = getattr(self.registry_store, "voices", None)
        if isinstance(entries, dict):
            entries = list(entries.values())
        index: dict[str, dict[str, Any]] = {}
        if isinstance(entries, (list, tuple)):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                voice_id = str(entry.get("voice_id") or "").strip()
                if voice_id:
                    index[voice_id] = entry
        if index:
            return index
        raw_index = getattr(self.registry_store, "_voice_index", None)
        if isinstance(raw_index, dict):
            for voice_id, entry in raw_index.items():
                if isinstance(entry, dict):
                    index[str(voice_id)] = entry
        return index

    def _local_active_voices(self) -> list[dict[str, Any]]:
        """Non-archived local voices used as the automatic casting pool."""
        if self.voice_store is None:
            return []
        try:
            profiles = self.voice_store.merge_with_server_voices(
                [], include_archived=False
            )
        except Exception as exc:  # noqa: BLE001 - fallback is best effort
            logger.warning("Unable to read local voices for fallback: %s", exc)
            return []
        return [profile.model_dump() for profile in profiles if not profile.archived]

    def _pick_fallback_voice(
        self,
        failed_voice_id: str,
        character: str,
        available: list[dict[str, Any]],
        cast_entries: list[Any],
    ) -> tuple[str, str] | None:
        """Best same-gender local replacement for one impacted character."""
        if not available:
            return None
        entry = next(
            (item for item in cast_entries if item.name == character), None
        )
        gender = str(getattr(entry, "gender", "U") or "U")
        age_group = str(getattr(entry, "ageGroup", "adult") or "adult")
        persona = str(getattr(entry, "persona", "") or "")
        persona_tags = list(getattr(entry, "personaTags", []) or [])
        timbre_tags = list(getattr(entry, "timbreTags", []) or [])
        ranked: list[Any] = []
        for candidate_gender in (gender, "U"):
            try:
                ranked = rank_voices_for_character(
                    available,
                    gender=candidate_gender,
                    age_group=age_group,
                    persona=persona,
                    persona_tags=persona_tags,
                    timbre_tags=timbre_tags,
                    exclude_ids={failed_voice_id},
                    limit=1,
                )
            except Exception as exc:  # noqa: BLE001 - degrade to any voice
                logger.warning(
                    "Ranking fallback voices failed for %s: %s", character, exc
                )
                ranked = []
            if ranked:
                break
        if ranked:
            chosen = ranked[0]
            return str(chosen.voice_id), str(chosen.name or chosen.voice_id)
        first = available[0]
        fallback_id = str(first.get("voice_id") or "").strip()
        if not fallback_id:
            return None
        return fallback_id, str(first.get("name") or fallback_id)

    def _apply_voice_fallbacks(
        self,
        book_hash: str,
        content_digest: str,
        plan: dict[str, Any] | list[Any],
        segments: list[ManifestSegment],
        failed_voice_ids: set[str],
    ) -> None:
        """Replace failed voices in memory, ``plan.json`` and unlocked cast."""
        available = self._local_active_voices()
        if not available:
            logger.warning(
                "No local voice available to replace failed voices: %s",
                sorted(failed_voice_ids),
            )
            return
        try:
            cast_entries = list(self.cast_store.load_cast(book_hash)) if book_hash else []
        except Exception as exc:  # noqa: BLE001 - plan rewrite must still happen
            logger.warning("Unable to load cast for voice fallback: %s", exc)
            cast_entries = []

        replacements: dict[tuple[str, str], tuple[str, str]] = {}
        for failed_voice_id in sorted(failed_voice_ids):
            characters = {
                str(segment.speaker or "")
                for segment in segments
                if str(segment.voiceId or "") == failed_voice_id
            }
            characters.update(
                str(entry.name or "")
                for entry in cast_entries
                if str(getattr(entry, "voice_id", "") or "") == failed_voice_id
            )
            for character in characters:
                fallback = self._pick_fallback_voice(
                    failed_voice_id, character, available, cast_entries
                )
                if fallback is None:
                    continue
                replacements[(failed_voice_id, character)] = fallback
                logger.warning(
                    "Voice %s is unavailable for %s; falling back to %s (%s)",
                    failed_voice_id,
                    character or "未命名角色",
                    fallback[1],
                    fallback[0],
                )

        if not replacements:
            logger.warning(
                "Failed voices remain without a local fallback: %s",
                sorted(failed_voice_ids),
            )
            return

        for segment in segments:
            voice_id = str(segment.voiceId or "")
            if voice_id not in failed_voice_ids:
                continue
            fallback = replacements.get(
                (voice_id, str(segment.speaker or ""))
            ) or replacements.get((voice_id, ""))
            if fallback is None:
                continue
            segment.voiceId, segment.voiceName = fallback

        updated_by_segment = {
            str(segment.segmentId): (str(segment.voiceId), str(segment.voiceName))
            for segment in segments
        }
        items = plan.get("segments") if isinstance(plan, dict) else plan
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                segment_id = str(
                    item.get("segmentId") or item.get("segment_id") or ""
                )
                if segment_id in updated_by_segment:
                    voice_id, voice_name = updated_by_segment[segment_id]
                    item["voiceId"] = voice_id
                    item["voiceName"] = voice_name
                    if "voice_id" in item:
                        item["voice_id"] = voice_id
                    if "voice_name" in item:
                        item["voice_name"] = voice_name
        try:
            self.pack_store.save_plan(book_hash, content_digest, plan)
        except Exception as exc:  # noqa: BLE001 - never abort the chapter
            logger.warning("Unable to persist fallback voices to plan.json: %s", exc)

        cast_changed = False
        for entry in cast_entries:
            voice_id = str(getattr(entry, "voice_id", "") or "")
            if voice_id not in failed_voice_ids:
                continue
            if bool(getattr(entry, "lockedByUser", False)):
                continue
            fallback = replacements.get(
                (voice_id, str(entry.name or ""))
            ) or replacements.get((voice_id, ""))
            if fallback is None:
                continue
            entry.voice_id, entry.voiceName = fallback
            cast_changed = True
        if cast_changed and book_hash:
            try:
                self.cast_store.save_cast(book_hash, cast_entries)
            except Exception as exc:  # noqa: BLE001 - never abort the chapter
                logger.warning("Unable to persist fallback voices to cast: %s", exc)

    async def _ensure_chapter_voices_ready(
        self,
        book_hash: str,
        content_digest: str,
        plan: dict[str, Any] | list[Any],
        segments: list[ManifestSegment],
    ) -> None:
        """Install and load registry voices before this chapter is synthesised.

        Download/reload failures are downgraded to a same-gender local voice and
        written back to the plan and unlocked cast entries; they never abort the
        whole chapter.  This method never runs inside ``_build_plan``.
        """
        if self.registry_store is None or self.voice_store is None:
            return
        urls = list(getattr(self.config, "voice_registry_urls", None) or [])
        if not urls or not bool(
            getattr(self.config, "auto_download_registry_voices", True)
        ):
            return

        wanted: list[str] = []
        for segment in segments:
            voice_id = str(getattr(segment, "voiceId", "") or "").strip()
            if voice_id and voice_id not in wanted:
                wanted.append(voice_id)
        if not wanted:
            return

        registry_index = self._registry_voice_index()
        if not registry_index:
            fetch = getattr(self.registry_store, "fetch_registries", None)
            if not callable(fetch):
                return
            try:
                await fetch(urls)
            except Exception as exc:  # noqa: BLE001 - degrade to local voices
                logger.warning(
                    "Registry fetch before chapter %s failed: %s",
                    content_digest,
                    exc,
                )
                return
            registry_index = self._registry_voice_index()

        provider_ids: set[str] = set()
        if self.provider is not None:
            try:
                listing = await self.provider.list_voices()
            except Exception as exc:  # noqa: BLE001 - local files still count
                logger.warning(
                    "Failed to list upstream voices before chapter %s: %s",
                    content_digest,
                    exc,
                )
            else:
                for item in listing or []:
                    if not isinstance(item, dict):
                        continue
                    voice_id = str(
                        item.get("voice_id")
                        or item.get("id")
                        or item.get("name")
                        or ""
                    ).strip()
                    if voice_id:
                        provider_ids.add(voice_id)

        missing_voice_ids: list[str] = []
        for voice_id in wanted:
            if voice_id in provider_ids:
                continue
            if (self.voice_store.voices_dir / f"{voice_id}.breeze").is_file():
                continue
            if voice_id in registry_index:
                missing_voice_ids.append(voice_id)
        if not missing_voice_ids:
            return

        if self._active_chapter is not None:
            self._active_chapter["message"] = "正在下载本章所需音色..."
        logger.info(
            "Chapter %s needs %d on-demand voice(s): %s",
            content_digest,
            len(missing_voice_ids),
            missing_voice_ids,
        )
        try:
            install_res = (
                await self.registry_store.install_voices(
                    missing_voice_ids, urls=urls
                )
                or {}
            )
        except Exception as exc:  # noqa: BLE001 - fallback below
            logger.warning(
                "On-demand voice install failed for chapter %s: %s",
                content_digest,
                exc,
            )
            install_res = {}
        downloaded_ids = list(install_res.get("installed") or []) + list(
            install_res.get("updated") or []
        )

        still_missing: set[str] = set()
        if downloaded_ids and self.engine_reloader is not None:
            if self._active_chapter is not None:
                self._active_chapter["message"] = "正在重启引擎加载新声纹..."
            try:
                reload_res = (
                    await self.engine_reloader.graceful_restart(
                        wait_ready=True, expected_voice_ids=downloaded_ids
                    )
                    or {}
                )
            except Exception as exc:  # noqa: BLE001 - all downloads degrade
                logger.warning(
                    "Engine restart after voice install failed for chapter %s: %s",
                    content_digest,
                    exc,
                )
                reload_res = {}
            still_missing = set(reload_res.get("missing_voice_ids") or [])
            if not reload_res.get("restarted"):
                still_missing.update(downloaded_ids)

        failed_voice_ids = (
            set(missing_voice_ids) - set(downloaded_ids)
        ) | still_missing
        if not failed_voice_ids:
            return
        self._apply_voice_fallbacks(
            book_hash, content_digest, plan, segments, failed_voice_ids
        )

    # -- cross-chapter director prefetch --------------------------------
    def _schedule_prefetch(
        self, current_book_hash: str, current_digest: str
    ) -> None:
        if self._prefetch_task is not None and not self._prefetch_task.done():
            return
        if not hasattr(self.pack_store, "get_upcoming_pending_chapters"):
            return
        self._prefetch_task = asyncio.create_task(
            self._prefetch_loop(current_book_hash, current_digest),
            name="studio-prefetch",
        )

    async def _prefetch_loop(
        self, current_book_hash: str, current_digest: str
    ) -> None:
        """Direct upcoming chapter plans while the current one is synthesising."""
        try:
            if not str(getattr(self.config, "llm_base_url", "") or "").strip():
                return
            limit = max(
                0,
                min(
                    3,
                    int(
                        getattr(self.config, "director_prefetch_chapters", 1)
                        or 0
                    ),
                ),
            )
            if limit <= 0:
                return
            candidates = self._prefetch_candidates(
                current_book_hash, current_digest, limit
            )
            for book_hash, row in candidates:
                if self.is_paused or self._stopping:
                    return
                digest = str(row.get("content_digest") or "")
                if not digest:
                    continue
                async with self._plan_lock:
                    if self.is_paused or self._stopping:
                        return
                    status = self._chapter_status(book_hash, digest)
                    if not status or str(status.get("status") or "") != "pending":
                        continue
                    if self._plan_has_segments(book_hash, digest):
                        continue
                    next_source = self.pack_store.load_source(book_hash, digest)
                    if next_source is None:
                        continue
                    try:
                        plan = await self._build_plan(next_source)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning(
                            "Director prefetch failed for %s: %s", digest, exc
                        )
                        continue
                    if self._stopping:
                        continue
                    # The book may have been deleted while the LLM was running.
                    status = self._chapter_status(book_hash, digest)
                    if not status or str(status.get("status") or "") != "pending":
                        continue
                    self.pack_store.save_plan(book_hash, digest, plan)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never let prefetch break the worker loop
            logger.warning("Director prefetch stopped: %s", exc)

    def _prefetch_candidates(
        self, current_book_hash: str, current_digest: str, limit: int
    ) -> list[tuple[str, dict[str, Any]]]:
        candidates: list[tuple[str, dict[str, Any]]] = []
        rows = self._upcoming_pending_chapters(
            book_hash=current_book_hash,
            exclude_digests={current_digest},
            limit=max(limit * 4, 4),
        )
        for row in rows:
            digest = str(row.get("content_digest") or "")
            if not digest or digest == current_digest:
                continue
            if self._plan_has_segments(current_book_hash, digest):
                continue
            if self._has_earlier_unplanned_chapter(current_book_hash, row):
                continue
            candidates.append((current_book_hash, row))
            if len(candidates) >= limit:
                return candidates
        if candidates:
            return candidates
        # Fall back to the earliest eligible chapter of another book.  Each
        # candidate is re-checked so CastStore chapter order is never skipped.
        for row in self._upcoming_pending_chapters(
            book_hash=None,
            exclude_digests={current_digest},
            limit=max(limit * 4, 8),
        ):
            book_hash = str(row.get("book_hash") or "")
            digest = str(row.get("content_digest") or "")
            if not book_hash or book_hash == current_book_hash or not digest:
                continue
            if self._plan_has_segments(book_hash, digest):
                continue
            if self._has_earlier_unplanned_chapter(book_hash, row):
                continue
            candidates.append((book_hash, row))
            break
        return candidates

    def _upcoming_pending_chapters(
        self,
        *,
        book_hash: str | None,
        exclude_digests: set[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        try:
            rows = self.pack_store.get_upcoming_pending_chapters(
                book_hash=book_hash,
                exclude_digests=exclude_digests,
                limit=limit,
            )
        except Exception as exc:
            logger.warning("Unable to list chapters for prefetch: %s", exc)
            return []
        return [row for row in (rows or []) if isinstance(row, dict)]

    def _chapter_status(
        self, book_hash: str, content_digest: str
    ) -> dict[str, Any] | None:
        try:
            row = self.pack_store.get_chapter_status(book_hash, content_digest)
        except Exception as exc:
            logger.warning("Unable to read chapter status for prefetch: %s", exc)
            return None
        return row if isinstance(row, dict) else None

    def _plan_has_segments(self, book_hash: str, content_digest: str) -> bool:
        try:
            plan = self.pack_store.load_plan(book_hash, content_digest)
        except Exception:
            return False
        items = plan.get("segments") if isinstance(plan, dict) else plan
        return isinstance(items, list) and bool(items)

    def _has_earlier_unplanned_chapter(
        self, book_hash: str, candidate: dict[str, Any]
    ) -> bool:
        getter = getattr(self.pack_store, "get_book_chapters", None)
        if getter is None:
            return True
        try:
            rows = list(getter(book_hash))
        except Exception as exc:
            logger.warning(
                "Unable to inspect chapter order for %s: %s", book_hash, exc
            )
            return True
        candidate_index = int(candidate.get("chapter_index") or 0)
        candidate_updated = float(candidate.get("updated_at") or 0.0)
        candidate_digest = str(candidate.get("content_digest") or "")
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_index = int(row.get("chapter_index") or 0)
            row_updated = float(row.get("updated_at") or 0.0)
            earlier = row_index < candidate_index or (
                row_index == candidate_index and row_updated < candidate_updated
            )
            if not earlier:
                continue
            digest = str(row.get("content_digest") or "")
            if not digest or digest == candidate_digest:
                continue
            if str(row.get("status") or "") not in {
                "pending",
                "directing",
                "failed",
            }:
                continue
            if self._plan_has_segments(book_hash, digest):
                continue
            return True
        return False

    @staticmethod
    def _progress(completed: int, total: int) -> float:
        if total <= 0:
            return 1.0
        return round(min(completed / total, 1.0), 4)

    async def _build_plan(self, source: dict[str, Any]) -> dict[str, Any]:
        paragraphs = list(source.get("paragraphs") or [])
        title = str(source.get("chapterTitle") or "")
        includes_title = bool(source.get("includesTitle"))
        chapter_index = int(source.get("chapterIndex") or 0)
        try:
            book_hash = self.pack_store.validate_book_hash(
                str(source.get("bookHash") or "")
            )
        except ValueError:
            book_hash = ""

        server_voices: list[Any] = []
        if self.provider is not None:
            try:
                server_voices = list(await self.provider.list_voices() or [])
            except Exception as exc:
                logger.warning("Failed to list upstream voices: %s", exc)
                server_voices = []

        all_local_voices: list[dict[str, Any]] = []
        if self.voice_store is not None:
            try:
                # Red line A: archived ids stay "valid" so existing books keep
                # their locked archived voices across cast merges.
                all_local_voices = [
                    profile.model_dump()
                    for profile in self.voice_store.merge_with_server_voices(
                        server_voices, include_archived=True
                    )
                ]
            except Exception as exc:
                logger.warning("Failed to merge server voices: %s", exc)
                all_local_voices = [
                    dict(voice)
                    for voice in server_voices
                    if isinstance(voice, dict)
                ]
        else:
            all_local_voices = [
                dict(voice) for voice in server_voices if isinstance(voice, dict)
            ]
        # The director only ever casts from active local voices; archived voices
        # remain in ``valid_voice_ids`` for cast sanitisation.
        active_local_voices = [
            voice
            for voice in all_local_voices
            if not bool(voice.get("archived"))
        ]

        valid_voice_ids: set[str] | None = None
        if all_local_voices:
            valid_voice_ids = {
                str(entry.get("voice_id") or entry.get("voiceId") or "").strip()
                for entry in all_local_voices
                if isinstance(entry, dict)
            }
            valid_voice_ids.discard("")

        registry_voices: list[dict[str, Any]] = []
        can_auto_restart = False
        if self.engine_reloader is not None:
            try:
                can_auto_restart = bool(self.engine_reloader.can_auto_restart())
            except Exception as exc:  # noqa: BLE001 - never break planning
                logger.warning("Unable to check engine auto-restart: %s", exc)
                can_auto_restart = False
        if (
            self.registry_store is not None
            and can_auto_restart
            and bool(getattr(self.config, "auto_download_registry_voices", True))
            and bool(getattr(self.config, "voice_registry_urls", None))
        ):
            registry_payload: dict[str, Any] = {}
            try:
                registry_payload = (
                    await self.registry_store.fetch_registries(
                        self.config.voice_registry_urls
                    )
                    or {}
                )
            except Exception as exc:  # noqa: BLE001 - planning continues offline
                logger.warning("Failed to fetch voice registries: %s", exc)
                registry_payload = {}
            local_ids = set(valid_voice_ids or ())
            for entry in registry_payload.get("voices") or []:
                if not isinstance(entry, dict):
                    continue
                if entry.get("compatible") is False:
                    continue
                voice_id = str(entry.get("voice_id") or "").strip()
                if not voice_id or voice_id in local_ids:
                    continue
                if (
                    self.voice_store is not None
                    and (
                        self.voice_store.voices_dir / f"{voice_id}.breeze"
                    ).is_file()
                ):
                    continue
                registry_voices.append(entry)
                if valid_voice_ids is None:
                    valid_voice_ids = set()
                valid_voice_ids.add(voice_id)

        book_cast: list[Any] = list(source.get("cast") or [])
        pronunciation_map: dict[str, str] = {}
        if book_hash:
            existing_cast = self.cast_store.load_cast(book_hash)
            if existing_cast:
                # A stale source snapshot may only contribute brand-new user
                # locks; everything else is already persisted in the cast store.
                locked_incoming = [
                    entry
                    for entry in list(source.get("cast") or [])
                    if _is_locked_cast_entry(entry)
                ]
                if locked_incoming:
                    book_cast = self.cast_store.merge_cast(
                        book_hash,
                        locked_incoming,
                        valid_voice_ids=valid_voice_ids,
                    )
                else:
                    book_cast = existing_cast
            else:
                book_cast = self.cast_store.merge_cast(
                    book_hash,
                    list(source.get("cast") or []),
                    valid_voice_ids=valid_voice_ids,
                )
            pronunciation_map.update(self.cast_store.load_pronunciation(book_hash))
        pronunciation_map.update(source.get("pronunciationMap") or {})

        prev_tail_paragraphs: list[str] | None = None
        if chapter_index > 0 and book_hash:
            try:
                previous = next(
                    (
                        row
                        for row in self.pack_store.get_book_chapters(book_hash)
                        if int(row.get("chapter_index") or 0) == chapter_index - 1
                    ),
                    None,
                )
            except ValueError:
                previous = None
            if previous is not None:
                previous_source = self.pack_store.load_source(
                    book_hash, str(previous.get("content_digest") or "")
                )
                if previous_source:
                    prev_tail_paragraphs = [
                        str(paragraph).strip()
                        for paragraph in previous_source.get("paragraphs") or []
                        if str(paragraph).strip()
                    ][-3:]

        effective_narrator_id = str(source.get("narratorVoiceId") or "")
        effective_narrator_name = str(source.get("narratorVoiceName") or "")
        if book_hash:
            saved_narrator = self.cast_store.load_narrator(book_hash)
            if (
                saved_narrator is not None
                and saved_narrator.lockedByUser
                and saved_narrator.voice_id
            ):
                if (
                    not valid_voice_ids
                    or saved_narrator.voice_id in valid_voice_ids
                ):
                    effective_narrator_id = saved_narrator.voice_id
                    effective_narrator_name = (
                        saved_narrator.voiceName or effective_narrator_name
                    )

        director = ChapterDirector(self.config)
        spans, cast = await director.direct_chapter(
            paragraphs=paragraphs,
            chapter_title=title,
            available_voices=active_local_voices,
            registry_voices=registry_voices,
            book_cast=book_cast,
            default_voices=source.get("defaultVoices") or {},
            chapter_index=chapter_index,
            chapter_url=str(source.get("chapterUrl") or ""),
            book_url=str(source.get("bookUrl") or ""),
            book_hash=str(source.get("bookHash") or ""),
            style_preset=str(source.get("stylePreset") or "default"),
            drama_mode=str(source.get("dramaMode") or "ai_director"),
            narrator_voice_id=effective_narrator_id,
            narrator_voice_name=effective_narrator_name,
            includes_title=includes_title,
            prev_tail_paragraphs=prev_tail_paragraphs,
        )
        director_mode = str(
            getattr(director, "last_director_mode", "") or "rule_only"
        )
        if book_hash:
            for primary_name, alias_name in getattr(
                director, "last_alias_merges", ()
            ):
                self.cast_store.merge_alias(
                    book_hash, primary_name, alias_name
                )
            self.cast_store.merge_cast(
                book_hash, cast, valid_voice_ids=valid_voice_ids
            )
        planned = split_directed_spans(
            spans,
            max_chars=int(self.config.max_segment_chars or 150),
            pronunciation_map=pronunciation_map,
            chapter_title=title,
            announce_title=bool(self.config.chapter_title_announce),
            includes_title=includes_title,
            narrator_voice_id=effective_narrator_id,
            narrator_voice_name=effective_narrator_name,
            pause_scale=float(getattr(self.config, "pause_scale", 1.0) or 1.0),
        )
        return {
            "schemaVersion": 2,
            "chapterTitle": title,
            "contentDigest": str(source.get("contentDigest") or ""),
            "directorMode": director_mode,
            "segments": [planned_segment_to_dict(item) for item in planned],
        }

    def _resolve_segment_cfg_scale(self, segment: ManifestSegment) -> float:
        """Resolve the CFG scale, honouring a manual per-segment override."""
        manual_cfg = getattr(segment, "cfgScale", None)
        emotion = segment.emotion
        text = segment.ttsText
        has_instruction = bool(emotion and emotion.strip())
        has_vocal_tag = any(tag in (text or "") for tag in OFFICIAL_VOCAL_TAGS)
        if manual_cfg is not None and not has_instruction and not has_vocal_tag:
            # Manual override on plain narration/dialogue is passed through as
            # requested by the regen/batch-regen contract.
            return float(manual_cfg)
        return select_cfg_scale(
            emotion,
            float(manual_cfg) if manual_cfg is not None else None,
            text=text,
            default_dialogue_cfg=float(
                getattr(self.config, "default_dialogue_cfg", 2.5) or 2.5
            ),
            emotion_level=getattr(segment, "emotionLevel", ""),
            mild_dialogue_cfg=float(
                getattr(self.config, "mild_dialogue_cfg", 1.7) or 1.7
            ),
        )

    def _segment_slot_cost(self, segment: ManifestSegment) -> int:
        """Return how many GPU slots a segment needs under Breeze's 2-slot rule."""
        provider_name = str(
            getattr(self.provider, "provider_name", "") or ""
        ).strip().lower()
        if provider_name in {"breeze-cpp", "fake", ""}:
            cfg = self._resolve_segment_cfg_scale(segment)
            return 2 if cfg != 1.0 else 1
        return 1

    async def _measure_opus_duration_ms(self, opus: bytes) -> int:
        """Measure duration from the Ogg/Opus headers, decoding only as a fallback."""
        duration_ms = ogg_opus_duration_ms(opus)
        if duration_ms is not None:
            return duration_ms
        decoded = await asyncio.to_thread(
            decode_audio_to_pcm, opus, SAMPLE_RATE, self.config.ffmpeg_bin
        )
        return int(len(decoded) / (SAMPLE_RATE * 2) * 1000)

    async def _synthesize_segment(
        self,
        segment: ManifestSegment,
        *,
        forced_seed: int | None = None,
        slot_budget: _SlotBudget | None = None,
        stats: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        retries = max(int(self.config.max_quality_retries or 0), 0)
        synth_start = time.monotonic()
        base_seed = (
            int(forced_seed)
            if forced_seed is not None
            else int(segment.seed or 42)
        )
        cost = self._segment_slot_cost(segment)
        resolved_cfg = self._resolve_segment_cfg_scale(segment)
        best: dict[str, Any] | None = None
        best_score = (len(_QUALITY_RANK) + 1, float("inf"))
        attempts_done = 0
        for attempt in range(retries + 1):
            seed = base_seed + attempt
            await self.priority_gate.wait_for_idle()
            if slot_budget is not None:
                async with slot_budget.acquire(cost):
                    await self.priority_gate.wait_for_idle()
                    self._active_slots += 1
                    try:
                        pcm = await self.provider.synthesize_pcm(
                            text=segment.ttsText,
                            voice_id=segment.voiceId,
                            instruction=segment.emotion,
                            cfg_scale=resolved_cfg,
                            seed=seed,
                            split_chars=int(self.config.max_segment_chars or 150),
                        )
                    finally:
                        self._active_slots = max(0, self._active_slots - 1)
                        if self._active_slots == 0:
                            self._slots_idle_event.set()
            else:
                self._active_slots += 1
                try:
                    pcm = await self.provider.synthesize_pcm(
                        text=segment.ttsText,
                        voice_id=segment.voiceId,
                        instruction=segment.emotion,
                        cfg_scale=resolved_cfg,
                        seed=seed,
                        split_chars=int(self.config.max_segment_chars or 150),
                    )
                finally:
                    self._active_slots = max(0, self._active_slots - 1)
                    if self._active_slots == 0:
                        self._slots_idle_event.set()
            # The GPU slot is released above; run the cheap in-memory PCM
            # pre-check before paying for an Opus encode.
            raw_pcm, rate = strip_wav_header_if_needed(pcm, SAMPLE_RATE)
            preprocessed = preprocess_pcm_in_memory(raw_pcm, rate)
            est_duration_ms = pcm_duration_ms(preprocessed, rate)
            flag, note = evaluate_speech_speed(
                segment.ttsText, est_duration_ms
            )
            attempts_done = attempt + 1
            if flag != "ok":
                if attempt < retries and stats is not None:
                    stats["skipped_encodes"] = (
                        stats.get("skipped_encodes", 0) + 1
                    )
                candidate = {
                    "segmentId": segment.segmentId,
                    "audioFile": f"{segment.segmentId}.opus",
                    "durationMs": est_duration_ms,
                    "qualityFlag": flag,
                    "qualityNote": note,
                    "seed": seed,
                    "opus": None,
                    "_pcm": pcm,
                }
                score = (
                    _QUALITY_RANK.get(flag, 2),
                    _speed_deviation(segment.ttsText, est_duration_ms),
                )
                if score < best_score:
                    best, best_score = candidate, score
                if attempt == retries:
                    break
                continue
            asr_mode = self.config.resolved_asr_check_mode()
            need_asr = should_run_asr_check(
                asr_mode, segment.ttsText, est_duration_ms, quality_flag=flag
            )
            if not need_asr:
                # No ASR gate: keep the PCM candidate and encode it once after
                # the loop instead of encoding every attempt.
                candidate = {
                    "segmentId": segment.segmentId,
                    "audioFile": f"{segment.segmentId}.opus",
                    "durationMs": est_duration_ms,
                    "qualityFlag": flag,
                    "qualityNote": note,
                    "seed": seed,
                    "opus": None,
                    "_pcm": pcm,
                }
                score = (
                    _QUALITY_RANK.get(flag, 2),
                    _speed_deviation(segment.ttsText, est_duration_ms),
                )
                if score < best_score:
                    best, best_score = candidate, score
                break
            opus = await asyncio.to_thread(
                postprocess_pcm_to_opus,
                pcm,
                SAMPLE_RATE,
                self.config.opus_bitrate,
                self.config.ffmpeg_bin,
                compression_level=self.config.opus_compression_level,
                tempo=float(getattr(self.config, "output_tempo", 1.0) or 1.0),
            )
            duration_ms = await self._measure_opus_duration_ms(opus)
            if flag == "ok" and should_run_asr_check(
                asr_mode, segment.ttsText, est_duration_ms, quality_flag=flag
            ):
                asr_flag, asr_note = await asyncio.to_thread(
                    evaluate_asr_quality,
                    opus,
                    segment.ttsText,
                    enabled=True,
                    model_name=self.config.asr_check_model,
                    max_cer=self.config.asr_check_max_cer,
                    transcriber=self._asr_transcriber,
                    ffmpeg_bin=self.config.ffmpeg_bin,
                    device=self.config.asr_check_device,
                    compute_type=self.config.asr_check_compute_type,
                )
                if asr_flag == "warn_asr":
                    flag, note = "warn_asr", asr_note
            candidate = {
                "segmentId": segment.segmentId,
                "audioFile": f"{segment.segmentId}.opus",
                "durationMs": duration_ms,
                "qualityFlag": flag,
                "qualityNote": note,
                "seed": seed,
                "opus": opus,
                "_pcm": pcm,
            }
            score = (
                _QUALITY_RANK.get(flag, 2),
                _speed_deviation(segment.ttsText, est_duration_ms),
            )
            if score < best_score:
                best, best_score = candidate, score
            if flag == "ok":
                break
        if best is None:  # pragma: no cover - retries >= 0 always runs once
            raise RuntimeError(f"Unable to synthesise {segment.segmentId}")
        if stats is not None and attempts_done > 1:
            stats["retries"] = stats.get("retries", 0) + attempts_done - 1
        winning_pcm = best.pop("_pcm")
        if best["opus"] is None:
            opus = await asyncio.to_thread(
                postprocess_pcm_to_opus,
                winning_pcm,
                SAMPLE_RATE,
                self.config.opus_bitrate,
                self.config.ffmpeg_bin,
                compression_level=self.config.opus_compression_level,
                tempo=float(getattr(self.config, "output_tempo", 1.0) or 1.0),
            )
            duration_ms = await self._measure_opus_duration_ms(opus)
            best["opus"] = opus
            best["durationMs"] = duration_ms
        self._metric_samples.append(
            (
                len(segment.ttsText),
                max(time.monotonic() - synth_start, 0.001),
                int(best.get("durationMs") or 0) / 1000.0,
            )
        )
        return best

    @staticmethod
    def _segment_identifier(item: Any) -> str:
        if not isinstance(item, dict):
            return ""
        return str(item.get("segmentId") or item.get("segment_id") or "")

    @staticmethod
    def _replace_leading_vocal_tag(text: str, tag: str) -> str:
        """Swap the leading official vocal tag without touching the sentence."""
        stripped = str(text or "").lstrip()
        for official in OFFICIAL_VOCAL_TAGS:
            if stripped.startswith(official):
                stripped = stripped[len(official):]
                break
        stripped = stripped.lstrip()
        return f"{tag}{stripped}" if tag else stripped

    @staticmethod
    def _merge_segment_item(
        item: Any,
        segment: ManifestSegment,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """Apply a freshly synthesised segment onto a plan/manifest item."""
        merged = dict(item) if isinstance(item, dict) else {}
        merged.update(planned_segment_to_dict(StudioWorker._as_planned(segment)))
        merged["segmentId"] = segment.segmentId
        merged["audioFile"] = str(
            result.get("audioFile") or f"{segment.segmentId}.opus"
        )
        merged["durationMs"] = int(result.get("durationMs") or 0)
        merged["qualityFlag"] = str(result.get("qualityFlag") or "ok")
        merged["qualityNote"] = str(result.get("qualityNote") or "")
        merged["seed"] = int(result.get("seed") or segment.seed or 42)
        merged["pauseAfterMs"] = int(
            result.get("pauseAfterMs", segment.pauseAfterMs) or 0
        )
        merged["cfgScale"] = getattr(segment, "cfgScale", None)
        return merged

    async def regenerate_segment(
        self,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        *,
        speaker: str | None = None,
        voice_id: str | None = None,
        emotion: str | None = None,
        vocal_tag: str | None = None,
        tts_text: str | None = None,
        seed: int | None = None,
        cfg_scale: float | None = None,
        pause_after_ms: int | None = None,
    ) -> dict[str, Any]:
        """Re-synthesise one existing segment and refresh every pack artefact."""
        book_hash = self.pack_store.validate_book_hash(book_hash)
        content_digest = self.pack_store.validate_content_digest(content_digest)
        segment_id = self.pack_store.validate_segment_id(segment_id)
        if cfg_scale is not None:
            cfg_scale = float(cfg_scale)
            if not 1.0 <= cfg_scale <= 3.5:
                raise ValueError("cfg_scale must be between 1.0 and 3.5")
        if pause_after_ms is not None:
            pause_after_ms = int(pause_after_ms)
            if not 0 <= pause_after_ms <= 3000:
                raise ValueError("pause_after_ms must be between 0 and 3000")

        manifest = self.pack_store.load_manifest(book_hash, content_digest)
        if not manifest:
            raise FileNotFoundError(
                f"Pack manifest not found for {book_hash}/{content_digest}"
            )
        manifest_segments = manifest.get("segments")
        if not isinstance(manifest_segments, list):
            manifest_segments = []
        target_index = next(
            (
                index
                for index, item in enumerate(manifest_segments)
                if self._segment_identifier(item) == segment_id
            ),
            -1,
        )
        if target_index < 0:
            raise KeyError(segment_id)

        segment = _coerce_segment(
            dict(manifest_segments[target_index]), target_index
        )
        data = segment.model_dump()
        data["segmentId"] = segment_id

        if speaker is not None:
            data["speaker"] = str(speaker)
        if voice_id is not None:
            clean_voice_id = str(voice_id).strip()
            data["voiceId"] = clean_voice_id
            voice_entry = None
            if clean_voice_id and self.voice_store is not None:
                try:
                    voice_entry = self.voice_store.get_voice(clean_voice_id)
                except Exception:  # pragma: no cover - catalog is best effort
                    voice_entry = None
            data["voiceName"] = str(
                (voice_entry or {}).get("name") or clean_voice_id
            )
        if emotion is not None:
            data["emotion"] = str(emotion)
        if vocal_tag is not None:
            clean_tag = sanitize_vocal_tag(vocal_tag)
            data["vocalTag"] = clean_tag
            if tts_text is None:
                data["ttsText"] = self._replace_leading_vocal_tag(
                    str(data.get("ttsText") or ""), clean_tag
                )
        if tts_text is not None:
            data["ttsText"] = str(tts_text)
        if cfg_scale is not None:
            data["cfgScale"] = cfg_scale
        if pause_after_ms is not None:
            data["pauseAfterMs"] = pause_after_ms
        segment = ManifestSegment(**data)

        seed_base = (
            int(seed) if seed is not None else int(segment.seed or 42) + 1
        )
        existing_meta = (
            dict(manifest_segments[target_index])
            if isinstance(manifest_segments[target_index], dict)
            else {}
        )
        result = await self._synthesize_segment(segment, forced_seed=seed_base)
        opus = result.pop("opus")
        result["cfgScale"] = segment.cfgScale
        result["pauseAfterMs"] = int(segment.pauseAfterMs or 0)
        self.pack_store.archive_existing_take_if_needed(
            book_hash, content_digest, segment_id, existing_meta
        )
        self.pack_store.write_segment(
            book_hash, content_digest, segment_id, opus
        )
        self.pack_store.record_new_take(
            book_hash, content_digest, segment_id, opus, dict(result)
        )

        results = self.pack_store.load_segment_results(book_hash, content_digest)
        results[segment_id] = result
        self.pack_store.save_segment_results(book_hash, content_digest, results)

        plan = self.pack_store.load_plan(book_hash, content_digest)
        if isinstance(plan, dict):
            plan_segments = plan.get("segments")
            if isinstance(plan_segments, list):
                changed = False
                for index, item in enumerate(plan_segments):
                    if self._segment_identifier(item) == segment_id:
                        plan_segments[index] = self._merge_segment_item(
                            item, segment, result
                        )
                        changed = True
                if changed:
                    self.pack_store.save_plan(
                        book_hash, content_digest, plan
                    )

        updated_segments: list[Any] = []
        warn_count = 0
        for index, item in enumerate(manifest_segments):
            if index == target_index:
                updated = self._merge_segment_item(item, segment, result)
            else:
                updated = dict(item) if isinstance(item, dict) else item
            updated_segments.append(updated)
            if (
                isinstance(updated, dict)
                and str(updated.get("qualityFlag") or "ok") != "ok"
            ):
                warn_count += 1

        row = self.pack_store.get_chapter_status(book_hash, content_digest) or {}
        old_version = max(
            int(manifest.get("packVersion") or 0),
            int(row.get("pack_version") or 0),
        )
        pack_version = max(int(time.time()), old_version + 1)

        updated_manifest = dict(manifest)
        updated_manifest["packVersion"] = pack_version
        updated_manifest["warnCount"] = warn_count
        updated_manifest["segments"] = updated_segments
        self.pack_store.save_manifest_atomic(
            book_hash, content_digest, updated_manifest
        )
        self.pack_store.mark_chapter_ready(
            book_hash, content_digest, pack_version, warn_count
        )

        response_segment = _coerce_segment(
            updated_segments[target_index], target_index
        )
        return {
            "bookHash": book_hash,
            "contentDigest": content_digest,
            "packVersion": pack_version,
            "warnCount": warn_count,
            "segment": response_segment.model_dump(),
            "segmentAudioUrl": (
                f"/api/studio/packs/{book_hash}/{content_digest}"
                f"/segments/{segment_id}.opus?v={pack_version}"
            ),
        }

    async def regenerate_segments_batch(
        self,
        book_hash: str,
        content_digest: str,
        segment_ids: Sequence[str],
        *,
        speaker: str | None = None,
        voice_id: str | None = None,
        emotion: str | None = None,
        vocal_tag: str | None = None,
        tts_text: str | None = None,
        seed: int | None = None,
        cfg_scale: float | None = None,
        pause_after_ms: int | None = None,
        check_cancelled: Callable[[], None] | None = None,
        on_segment_done: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Re-synthesise several segments concurrently and flush in batches.

        Unlike :meth:`regenerate_segment` this reuses the worker's slot budget
        so a batch runs as wide as ``tts_parallel_slots`` allows, merges every
        finished segment in memory and only rewrites the shared pack artefacts
        periodically.  Callers already hold a system hold (exclusive inference),
        so this method must never wait for the pause gate.
        """
        book_hash = self.pack_store.validate_book_hash(book_hash)
        content_digest = self.pack_store.validate_content_digest(content_digest)
        clean_ids: list[str] = []
        seen_ids: set[str] = set()
        for segment_id in segment_ids:
            clean_id = self.pack_store.validate_segment_id(segment_id)
            if clean_id not in seen_ids:
                seen_ids.add(clean_id)
                clean_ids.append(clean_id)
        if cfg_scale is not None:
            cfg_scale = float(cfg_scale)
            if not 1.0 <= cfg_scale <= 3.5:
                raise ValueError("cfg_scale must be between 1.0 and 3.5")
        if pause_after_ms is not None:
            pause_after_ms = int(pause_after_ms)
            if not 0 <= pause_after_ms <= 3000:
                raise ValueError("pause_after_ms must be between 0 and 3000")
        if not clean_ids:
            return {
                "bookHash": book_hash,
                "contentDigest": content_digest,
                "packVersion": 0,
                "warnCount": 0,
                "regenerated": 0,
            }

        manifest = self.pack_store.load_manifest(book_hash, content_digest)
        if not manifest:
            raise FileNotFoundError(
                f"Pack manifest not found for {book_hash}/{content_digest}"
            )
        results = self.pack_store.load_segment_results(book_hash, content_digest)
        plan = self.pack_store.load_plan(book_hash, content_digest)
        manifest_segments = manifest.get("segments")
        if not isinstance(manifest_segments, list):
            manifest_segments = []
        plan_segments = (
            plan.get("segments")
            if isinstance(plan, dict) and isinstance(plan.get("segments"), list)
            else None
        )

        clean_voice_id = str(voice_id).strip() if voice_id is not None else None
        voice_name: str | None = None
        if clean_voice_id is not None:
            voice_entry = None
            if clean_voice_id and self.voice_store is not None:
                try:
                    voice_entry = self.voice_store.get_voice(clean_voice_id)
                except Exception:  # pragma: no cover - catalog is best effort
                    voice_entry = None
            voice_name = str((voice_entry or {}).get("name") or clean_voice_id)

        states: list[dict[str, Any]] = []
        for segment_id in clean_ids:
            target_index = next(
                (
                    index
                    for index, item in enumerate(manifest_segments)
                    if self._segment_identifier(item) == segment_id
                ),
                -1,
            )
            if target_index < 0:
                raise KeyError(segment_id)
            segment = _coerce_segment(
                dict(manifest_segments[target_index]), target_index
            )
            data = segment.model_dump()
            data["segmentId"] = segment_id
            if speaker is not None:
                data["speaker"] = str(speaker)
            if clean_voice_id is not None:
                data["voiceId"] = clean_voice_id
                data["voiceName"] = voice_name
            if emotion is not None:
                data["emotion"] = str(emotion)
            if vocal_tag is not None:
                clean_tag = sanitize_vocal_tag(vocal_tag)
                data["vocalTag"] = clean_tag
                if tts_text is None:
                    data["ttsText"] = self._replace_leading_vocal_tag(
                        str(data.get("ttsText") or ""), clean_tag
                    )
            if tts_text is not None:
                data["ttsText"] = str(tts_text)
            if cfg_scale is not None:
                data["cfgScale"] = cfg_scale
            if pause_after_ms is not None:
                data["pauseAfterMs"] = pause_after_ms
            segment = ManifestSegment(**data)
            seed_base = (
                int(seed) if seed is not None else int(segment.seed or 42) + 1
            )
            existing_meta = (
                dict(manifest_segments[target_index])
                if isinstance(manifest_segments[target_index], dict)
                else {}
            )
            states.append(
                {
                    "segment": segment,
                    "target_index": target_index,
                    "existing_meta": existing_meta,
                    "seed_base": seed_base,
                }
            )

        state_by_id = {state["segment"].segmentId: state for state in states}
        updated_segments: list[Any] = [
            dict(item) if isinstance(item, dict) else item
            for item in manifest_segments
        ]

        capacity = max(1, int(getattr(self.config, "tts_parallel_slots", 1) or 1))
        slot_budget = _SlotBudget(capacity)
        in_flight_sem = asyncio.Semaphore(capacity + 2)
        state_lock = asyncio.Lock()
        flush_lock = asyncio.Lock()
        flush_interval = max(
            1, int(getattr(self.config, "segment_flush_interval", 5) or 5)
        )
        row = self.pack_store.get_chapter_status(book_hash, content_digest) or {}
        pack_version = max(
            int(manifest.get("packVersion") or 0),
            int(row.get("pack_version") or 0),
        )
        warn_count = 0
        regenerated = 0
        dirty_since_flush = 0
        plan_dirty = False
        last_flush_ts = time.monotonic()

        async def _flush_progress() -> None:
            nonlocal dirty_since_flush, last_flush_ts, pack_version
            nonlocal warn_count, plan_dirty
            async with flush_lock:
                async with state_lock:
                    if dirty_since_flush <= 0:
                        return
                    results_snapshot = dict(results)
                    segments_snapshot = list(updated_segments)
                    plan_snapshot: dict[str, Any] | None = None
                    if plan_segments is not None and isinstance(plan, dict):
                        plan_snapshot = dict(plan)
                        plan_snapshot["segments"] = list(plan_segments)
                    flush_plan = plan_dirty
                    dirty_snapshot = dirty_since_flush
                    warn_count = sum(
                        1
                        for item in segments_snapshot
                        if isinstance(item, dict)
                        and str(item.get("qualityFlag") or "ok") != "ok"
                    )
                    pack_version = max(int(time.time()), pack_version + 1)
                    manifest_snapshot = dict(manifest)
                    manifest_snapshot["packVersion"] = pack_version
                    manifest_snapshot["warnCount"] = warn_count
                    manifest_snapshot["segments"] = segments_snapshot
                    dirty_since_flush = 0
                    plan_dirty = False
                    last_flush_ts = time.monotonic()
                try:
                    await asyncio.to_thread(
                        self.pack_store.save_segment_results,
                        book_hash,
                        content_digest,
                        results_snapshot,
                    )
                    if flush_plan and plan_snapshot is not None:
                        await asyncio.to_thread(
                            self.pack_store.save_plan,
                            book_hash,
                            content_digest,
                            plan_snapshot,
                        )
                    await asyncio.to_thread(
                        self.pack_store.save_manifest_atomic,
                        book_hash,
                        content_digest,
                        manifest_snapshot,
                    )
                    await asyncio.to_thread(
                        self.pack_store.mark_chapter_ready,
                        book_hash,
                        content_digest,
                        pack_version,
                        warn_count,
                    )
                except BaseException:
                    # A cancelled/failed flush must not swallow the progress it
                    # was meant to persist; the final flush will retry it.
                    async with state_lock:
                        dirty_since_flush += dirty_snapshot
                        if flush_plan:
                            plan_dirty = True
                    raise

        async def _run_flush() -> None:
            # ``to_thread`` cannot be interrupted; wait for the worker thread to
            # finish before a cancellation can start a competing atomic write.
            flush_task = asyncio.create_task(_flush_progress())
            try:
                await asyncio.shield(flush_task)
            except BaseException:
                await asyncio.gather(flush_task, return_exceptions=True)
                raise

        async def _run_one(state: dict[str, Any]) -> None:
            nonlocal regenerated, dirty_since_flush, plan_dirty
            if check_cancelled is not None:
                check_cancelled()
            async with in_flight_sem:
                if check_cancelled is not None:
                    check_cancelled()
                segment: ManifestSegment = state["segment"]
                segment_id = segment.segmentId
                result = await self._synthesize_segment(
                    segment,
                    forced_seed=state["seed_base"],
                    slot_budget=slot_budget,
                )
                opus = result.pop("opus")
                result["cfgScale"] = segment.cfgScale
                result["pauseAfterMs"] = int(segment.pauseAfterMs or 0)
                existing_meta = state["existing_meta"]
                target_index = state["target_index"]

                def _write() -> None:
                    self.pack_store.archive_existing_take_if_needed(
                        book_hash, content_digest, segment_id, existing_meta
                    )
                    self.pack_store.write_segment(
                        book_hash, content_digest, segment_id, opus
                    )
                    self.pack_store.record_new_take(
                        book_hash,
                        content_digest,
                        segment_id,
                        opus,
                        dict(result),
                    )

                await asyncio.to_thread(_write)
            async with state_lock:
                results[segment_id] = result
                if plan_segments is not None:
                    for index, item in enumerate(plan_segments):
                        if self._segment_identifier(item) == segment_id:
                            plan_segments[index] = self._merge_segment_item(
                                item, segment, result
                            )
                            plan_dirty = True
                merged = self._merge_segment_item(
                    manifest_segments[target_index], segment, result
                )
                updated_segments[target_index] = merged
                regenerated += 1
                dirty_since_flush += 1
                should_flush = (
                    dirty_since_flush >= flush_interval
                    or (time.monotonic() - last_flush_ts) >= 3.0
                )
            if on_segment_done is not None:
                on_segment_done(segment_id, result)
            if should_flush:
                await _run_flush()

        ordered = _order_pending_segments(
            [state["segment"] for state in states],
            self._segment_slot_cost,
            capacity,
        )
        tasks = [
            asyncio.create_task(
                _run_one(state_by_id[segment.segmentId]),
                name=f"segment-{segment.segmentId}",
            )
            for segment in ordered
        ]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            if dirty_since_flush > 0:
                await _run_flush()

        return {
            "bookHash": book_hash,
            "contentDigest": content_digest,
            "packVersion": pack_version,
            "warnCount": warn_count,
            "regenerated": regenerated,
        }

    @staticmethod
    def _apply_take_meta(
        item: dict[str, Any], meta: dict[str, Any], segment_id: str
    ) -> dict[str, Any]:
        updated = dict(item)
        updated["segmentId"] = segment_id
        updated["audioFile"] = f"{segment_id}.opus"
        updated["durationMs"] = int(meta.get("durationMs") or 0)
        updated["qualityFlag"] = str(meta.get("qualityFlag") or "ok")
        updated["qualityNote"] = str(meta.get("qualityNote") or "")
        updated["seed"] = int(meta.get("seed") or 42)
        updated["cfgScale"] = meta.get("cfgScale")
        updated["pauseAfterMs"] = int(meta.get("pauseAfterMs") or 0)
        return updated

    @staticmethod
    def _segment_audio_url(
        book_hash: str, content_digest: str, segment_id: str, pack_version: int
    ) -> str:
        return (
            f"/api/studio/packs/{book_hash}/{content_digest}"
            f"/segments/{segment_id}.opus?v={pack_version}"
        )

    async def update_segment_timing(
        self,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        pause_after_ms: int,
    ) -> dict[str, Any]:
        """Change only the inter-segment pause; no TTS inference is triggered."""
        book_hash = self.pack_store.validate_book_hash(book_hash)
        content_digest = self.pack_store.validate_content_digest(content_digest)
        segment_id = self.pack_store.validate_segment_id(segment_id)
        pause_after_ms = int(pause_after_ms)
        if not 0 <= pause_after_ms <= 3000:
            raise ValueError("pause_after_ms must be between 0 and 3000")

        manifest = self.pack_store.load_manifest(book_hash, content_digest)
        if not manifest:
            raise FileNotFoundError(
                f"Pack manifest not found for {book_hash}/{content_digest}"
            )
        segments = manifest.get("segments")
        if not isinstance(segments, list):
            segments = []
        target_index = next(
            (
                index
                for index, item in enumerate(segments)
                if self._segment_identifier(item) == segment_id
            ),
            -1,
        )
        if target_index < 0:
            raise KeyError(segment_id)
        updated_segments = [
            dict(item) if isinstance(item, dict) else item for item in segments
        ]
        updated_segments[target_index]["pauseAfterMs"] = pause_after_ms

        plan = self.pack_store.load_plan(book_hash, content_digest)
        if isinstance(plan, dict):
            plan_segments = plan.get("segments")
            if isinstance(plan_segments, list):
                for index, item in enumerate(plan_segments):
                    if self._segment_identifier(item) == segment_id:
                        plan_segments[index] = dict(item)
                        plan_segments[index]["pauseAfterMs"] = pause_after_ms
                self.pack_store.save_plan(book_hash, content_digest, plan)

        results = self.pack_store.load_segment_results(book_hash, content_digest)
        existing_result = results.get(segment_id)
        result_item = (
            dict(existing_result) if isinstance(existing_result, dict) else {}
        )
        result_item["pauseAfterMs"] = pause_after_ms
        results[segment_id] = result_item
        self.pack_store.save_segment_results(
            book_hash, content_digest, results
        )

        row = self.pack_store.get_chapter_status(book_hash, content_digest) or {}
        old_version = max(
            int(manifest.get("packVersion") or 0),
            int(row.get("pack_version") or 0),
        )
        pack_version = max(int(time.time()), old_version + 1)
        warn_count = int(manifest.get("warnCount") or 0)

        updated_manifest = dict(manifest)
        updated_manifest["packVersion"] = pack_version
        updated_manifest["warnCount"] = warn_count
        updated_manifest["segments"] = updated_segments
        self.pack_store.save_manifest_atomic(
            book_hash, content_digest, updated_manifest
        )
        self.pack_store.mark_chapter_ready(
            book_hash, content_digest, pack_version, warn_count
        )
        response_segment = _coerce_segment(
            updated_segments[target_index], target_index
        )
        return {
            "bookHash": book_hash,
            "contentDigest": content_digest,
            "packVersion": pack_version,
            "warnCount": warn_count,
            "segment": response_segment.model_dump(),
            "segmentAudioUrl": self._segment_audio_url(
                book_hash, content_digest, segment_id, pack_version
            ),
        }

    async def activate_segment_take(
        self,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        take_id: str,
    ) -> dict[str, Any]:
        """Roll the audio and metadata of a segment back to one archived take."""
        book_hash = self.pack_store.validate_book_hash(book_hash)
        content_digest = self.pack_store.validate_content_digest(content_digest)
        segment_id = self.pack_store.validate_segment_id(segment_id)
        take_id = self.pack_store.validate_take_id(take_id)

        manifest = self.pack_store.load_manifest(book_hash, content_digest)
        if not manifest:
            raise FileNotFoundError(
                f"Pack manifest not found for {book_hash}/{content_digest}"
            )
        meta = self.pack_store.activate_take(
            book_hash, content_digest, segment_id, take_id
        )

        segments = manifest.get("segments")
        if not isinstance(segments, list):
            segments = []
        target_index = next(
            (
                index
                for index, item in enumerate(segments)
                if self._segment_identifier(item) == segment_id
            ),
            -1,
        )
        if target_index < 0:
            raise KeyError(segment_id)
        updated_segments: list[Any] = []
        warn_count = 0
        for index, item in enumerate(segments):
            base = dict(item) if isinstance(item, dict) else {}
            if index == target_index:
                base = self._apply_take_meta(base, meta, segment_id)
            updated_segments.append(base)
            if str(base.get("qualityFlag") or "ok") != "ok":
                warn_count += 1

        plan = self.pack_store.load_plan(book_hash, content_digest)
        if isinstance(plan, dict):
            plan_segments = plan.get("segments")
            if isinstance(plan_segments, list):
                for index, item in enumerate(plan_segments):
                    if self._segment_identifier(item) == segment_id:
                        plan_segments[index] = self._apply_take_meta(
                            dict(item), meta, segment_id
                        )
                self.pack_store.save_plan(book_hash, content_digest, plan)

        results = self.pack_store.load_segment_results(book_hash, content_digest)
        existing_result = results.get(segment_id)
        result_item = (
            dict(existing_result) if isinstance(existing_result, dict) else {}
        )
        results[segment_id] = self._apply_take_meta(
            result_item, meta, segment_id
        )
        self.pack_store.save_segment_results(
            book_hash, content_digest, results
        )

        row = self.pack_store.get_chapter_status(book_hash, content_digest) or {}
        old_version = max(
            int(manifest.get("packVersion") or 0),
            int(row.get("pack_version") or 0),
        )
        pack_version = max(int(time.time()), old_version + 1)
        updated_manifest = dict(manifest)
        updated_manifest["packVersion"] = pack_version
        updated_manifest["warnCount"] = warn_count
        updated_manifest["segments"] = updated_segments
        self.pack_store.save_manifest_atomic(
            book_hash, content_digest, updated_manifest
        )
        self.pack_store.mark_chapter_ready(
            book_hash, content_digest, pack_version, warn_count
        )
        response_segment = _coerce_segment(
            updated_segments[target_index], target_index
        )
        return {
            "bookHash": book_hash,
            "contentDigest": content_digest,
            "packVersion": pack_version,
            "warnCount": warn_count,
            "segment": response_segment.model_dump(),
            "segmentAudioUrl": self._segment_audio_url(
                book_hash, content_digest, segment_id, pack_version
            ),
        }

    def _publish_manifest(
        self,
        book_hash: str,
        content_digest: str,
        source: dict[str, Any],
        segments: list[ManifestSegment],
        results: dict[str, Any],
        director_mode: str = "",
    ) -> None:
        previous = self.pack_store.load_manifest(book_hash, content_digest) or {}
        plan = self.pack_store.load_plan(book_hash, content_digest) or {}
        row = self.pack_store.get_chapter_status(book_hash, content_digest) or {}
        old_version = max(
            int(previous.get("packVersion") or 0),
            int(row.get("pack_version") or 0),
        )
        pack_version = max(int(time.time()), old_version + 1)

        manifest_segments: list[dict[str, Any]] = []
        warn_count = 0
        for segment in segments:
            item = planned_segment_to_dict(self._as_planned(segment))
            result = results.get(segment.segmentId) or {}
            item["audioFile"] = str(
                result.get("audioFile") or f"{segment.segmentId}.opus"
            )
            item["durationMs"] = int(result.get("durationMs") or 0)
            item["qualityFlag"] = str(
                result.get("qualityFlag") or item.get("qualityFlag") or "ok"
            )
            item["qualityNote"] = str(result.get("qualityNote") or "")
            item["seed"] = int(result.get("seed") or item.get("seed") or 42)
            if item["qualityFlag"] != "ok":
                warn_count += 1
            manifest_segments.append(item)

        manifest = {
            "schemaVersion": 2,
            "packVersion": pack_version,
            "bookUrl": str(source.get("bookUrl") or ""),
            "bookHash": book_hash,
            "chapterUrl": str(source.get("chapterUrl") or ""),
            "chapterIndex": int(source.get("chapterIndex") or 0),
            "chapterTitle": str(source.get("chapterTitle") or ""),
            "contentDigest": content_digest,
            "includesTitle": bool(source.get("includesTitle")),
            "offsetEncoding": "utf16",
            "audioCodec": "opus",
            "sampleRate": 48000,
            "ttsProvider": str(getattr(self.provider, "provider_name", "") or ""),
            "directorMode": str(
                director_mode
                or (plan.get("directorMode") if isinstance(plan, dict) else "")
                or ""
            ),
            "warnCount": warn_count,
            "segments": manifest_segments,
        }
        self.pack_store.save_manifest_atomic(book_hash, content_digest, manifest)
        self.pack_store.mark_chapter_ready(
            book_hash, content_digest, pack_version, warn_count
        )

    @staticmethod
    def _as_planned(segment: ManifestSegment) -> PlannedSegment:
        """Bridge back to the splitter dataclass for camelCase serialisation."""
        return PlannedSegment(
            segment_id=segment.segmentId,
            paragraph_index=segment.paragraphIndex,
            segment_index=segment.segmentIndex,
            is_last_in_paragraph=segment.isLastInParagraph,
            char_offset_in_paragraph=segment.charOffsetInParagraph,
            char_length=segment.charLength,
            text=segment.text,
            tts_text=segment.ttsText,
            is_dialogue=segment.isDialogue,
            speaker=segment.speaker,
            voice_id=segment.voiceId,
            voice_name=segment.voiceName,
            emotion=segment.emotion,
            emotion_level=str(getattr(segment, "emotionLevel", "") or ""),
            vocal_tag=segment.vocalTag,
            seed=segment.seed,
            audio_file=segment.audioFile,
            duration_ms=segment.durationMs,
            pause_after_ms=segment.pauseAfterMs,
            quality_flag=segment.qualityFlag,
            quality_note=segment.qualityNote,
        )


__all__ = ["StudioWorker", "planned_segment_to_dict"]
