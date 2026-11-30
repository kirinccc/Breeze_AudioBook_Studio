"""Async chapter worker: direct -> split -> synthesise -> manifest.

The worker is deliberately restart-safe.  ``plan.json`` and
``segment_results.json`` are written atomically, so killing the process halfway
through a chapter only loses the segment that was in flight.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from typing import Any

from ..config import StudioConfig
from ..providers.breeze_cpp import select_cfg_scale
from ..schemas import ManifestSegment
from ..store.cast_store import CastStore
from .audio_post import (
    SAMPLE_RATE,
    decode_audio_to_pcm,
    ogg_opus_duration_ms,
    postprocess_pcm_to_opus,
)
from .director import ChapterDirector
from .quality_gate import evaluate_asr_quality, evaluate_speech_speed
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
    """Weighted async semaphore bounding concurrent GPU (TTS) work.

    A plain semaphore cannot model Breeze's 2-slot rule for expressive
    synthesis: dialogue requests need two slots while narration needs one.
    Waiters are serialised by ``_wait_lock`` so a request is only admitted when
    its full weight fits, which keeps ``capacity == 1`` from deadlocking even
    when a caller asks for two slots (``need`` is clamped to ``capacity``).
    """

    def __init__(self, capacity: int) -> None:
        self.capacity = max(1, int(capacity))
        self._used = 0
        self._wait_lock = asyncio.Lock()
        self._cond = asyncio.Condition()

    @contextlib.asynccontextmanager
    async def acquire(self, cost: int = 1):
        need = max(1, min(int(cost), self.capacity))
        async with self._wait_lock:
            async with self._cond:
                while self._used + need > self.capacity:
                    await self._cond.wait()
                self._used += need
        try:
            yield
        finally:
            async with self._cond:
                self._used = max(0, self._used - need)
                self._cond.notify_all()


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
    ) -> None:
        self.pack_store = pack_store
        self.provider = provider
        self.voice_store = voice_store
        self.priority_gate = priority_gate or _ImmediateGate()
        self.config = config or StudioConfig()
        self.cast_store = (
            cast_store if cast_store is not None else CastStore(pack_store.data_dir)
        )
        self._asr_transcriber = asr_transcriber
        self.asr_transcriber = asr_transcriber
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._paused = False

    # -- queue controls -------------------------------------------------
    @property
    def is_paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False
        self._wake.set()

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
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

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
            if self._paused:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=2.0)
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
        source = self.pack_store.load_source(book_hash, content_digest)
        if source is None:
            raise ValueError(f"Missing source.json for {content_digest}")
        self.pack_store.update_chapter_progress(
            book_hash, content_digest, status="directing", error_message=""
        )

        plan = self.pack_store.load_plan(book_hash, content_digest)
        items: Any = plan.get("segments") if isinstance(plan, dict) else plan
        if not isinstance(items, list) or not items:
            plan = await self._build_plan(source)
            self.pack_store.save_plan(book_hash, content_digest, plan)
            items = plan.get("segments") or []

        segments = [
            _coerce_segment(item, index) for index, item in enumerate(items)
        ]
        total = len(segments)
        self.pack_store.update_chapter_progress(
            book_hash, content_digest, status="synthesizing", total_segments=total
        )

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

        if pending:
            capacity = max(
                1, int(getattr(self.config, "tts_parallel_slots", 1) or 1)
            )
            slot_budget = _SlotBudget(capacity)
            # One extra in-flight segment lets FFmpeg postprocessing and the
            # disk write overlap the next GPU synthesis even at capacity == 1.
            in_flight_sem = asyncio.Semaphore(capacity + 1)
            io_lock = asyncio.Lock()

            async def _run_one(segment: ManifestSegment) -> None:
                nonlocal completed
                async with in_flight_sem:
                    result = await self._synthesize_segment(
                        segment, slot_budget=slot_budget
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
                        snapshot = dict(results)
                        done_count = completed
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

            tasks = [
                asyncio.create_task(
                    _run_one(segment), name=f"segment-{segment.segmentId}"
                )
                for segment in pending
            ]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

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

        if self.voice_store is not None:
            try:
                voices = [
                    profile.model_dump()
                    for profile in self.voice_store.merge_with_server_voices(
                        server_voices
                    )
                ]
            except Exception as exc:
                logger.warning("Failed to merge server voices: %s", exc)
                voices = [
                    dict(voice)
                    for voice in server_voices
                    if isinstance(voice, dict)
                ]
        else:
            voices = [
                dict(voice) for voice in server_voices if isinstance(voice, dict)
            ]

        valid_voice_ids: set[str] | None = None
        if voices:
            valid_voice_ids = {
                str(entry.get("voice_id") or entry.get("voiceId") or "").strip()
                for entry in voices
                if isinstance(entry, dict)
            }
            valid_voice_ids.discard("")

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

        director = ChapterDirector(self.config)
        spans, cast = await director.direct_chapter(
            paragraphs=paragraphs,
            chapter_title=title,
            available_voices=voices,
            book_cast=book_cast,
            default_voices=source.get("defaultVoices") or {},
            chapter_index=chapter_index,
            chapter_url=str(source.get("chapterUrl") or ""),
            book_url=str(source.get("bookUrl") or ""),
            book_hash=str(source.get("bookHash") or ""),
            style_preset=str(source.get("stylePreset") or "default"),
            drama_mode=str(source.get("dramaMode") or "ai_director"),
            narrator_voice_id=str(source.get("narratorVoiceId") or ""),
            narrator_voice_name=str(source.get("narratorVoiceName") or ""),
            includes_title=includes_title,
            prev_tail_paragraphs=prev_tail_paragraphs,
        )
        director_mode = str(
            getattr(director, "last_director_mode", "") or "rule_only"
        )
        if book_hash:
            # Refresh per-speaker counters first, then merge the director's
            # richer cast (gender/persona/voice) without double counting lines.
            self.cast_store.update_after_chapter(
                book_hash,
                chapter_index,
                spans,
                valid_voice_ids=valid_voice_ids,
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
            narrator_voice_id=str(source.get("narratorVoiceId") or ""),
            narrator_voice_name=str(source.get("narratorVoiceName") or ""),
        )
        return {
            "schemaVersion": 2,
            "chapterTitle": title,
            "contentDigest": str(source.get("contentDigest") or ""),
            "directorMode": director_mode,
            "segments": [planned_segment_to_dict(item) for item in planned],
        }

    def _segment_slot_cost(self, segment: ManifestSegment) -> int:
        """Return how many GPU slots a segment needs under Breeze's 2-slot rule."""
        provider_name = str(
            getattr(self.provider, "provider_name", "") or ""
        ).strip().lower()
        if provider_name in {"breeze-cpp", "fake", ""}:
            cfg = select_cfg_scale(
                segment.emotion,
                None,
                text=segment.ttsText,
                default_dialogue_cfg=float(
                    getattr(self.config, "default_dialogue_cfg", 2.5) or 2.5
                ),
            )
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
    ) -> dict[str, Any]:
        retries = max(int(self.config.max_quality_retries or 0), 0)
        base_seed = (
            int(forced_seed)
            if forced_seed is not None
            else int(segment.seed or 42)
        )
        cost = self._segment_slot_cost(segment)
        best: dict[str, Any] | None = None
        best_rank = len(_QUALITY_RANK) + 1
        for attempt in range(retries + 1):
            seed = base_seed + attempt
            await self.priority_gate.wait_for_idle()
            if slot_budget is not None:
                async with slot_budget.acquire(cost):
                    await self.priority_gate.wait_for_idle()
                    pcm = await self.provider.synthesize_pcm(
                        text=segment.ttsText,
                        voice_id=segment.voiceId,
                        instruction=segment.emotion,
                        cfg_scale=None,
                        seed=seed,
                        split_chars=int(self.config.max_segment_chars or 150),
                    )
            else:
                pcm = await self.provider.synthesize_pcm(
                    text=segment.ttsText,
                    voice_id=segment.voiceId,
                    instruction=segment.emotion,
                    cfg_scale=None,
                    seed=seed,
                    split_chars=int(self.config.max_segment_chars or 150),
                )
            # The GPU slot is released above before the CPU/disk heavy encode.
            opus = await asyncio.to_thread(
                postprocess_pcm_to_opus,
                pcm,
                SAMPLE_RATE,
                self.config.opus_bitrate,
                self.config.ffmpeg_bin,
            )
            duration_ms = await self._measure_opus_duration_ms(opus)
            flag, note = evaluate_speech_speed(segment.ttsText, duration_ms)
            if flag == "ok" and self.config.asr_check_enabled:
                asr_flag, asr_note = await asyncio.to_thread(
                    evaluate_asr_quality,
                    opus,
                    segment.ttsText,
                    enabled=True,
                    model_name=self.config.asr_check_model,
                    max_cer=self.config.asr_check_max_cer,
                    transcriber=self._asr_transcriber,
                    ffmpeg_bin=self.config.ffmpeg_bin,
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
            }
            rank = _QUALITY_RANK.get(flag, 2)
            if rank < best_rank:
                best, best_rank = candidate, rank
            if flag == "ok":
                break
        if best is None:  # pragma: no cover - retries >= 0 always runs once
            raise RuntimeError(f"Unable to synthesise {segment.segmentId}")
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
    ) -> dict[str, Any]:
        """Re-synthesise one existing segment and refresh every pack artefact."""
        book_hash = self.pack_store.validate_book_hash(book_hash)
        content_digest = self.pack_store.validate_content_digest(content_digest)
        segment_id = self.pack_store.validate_segment_id(segment_id)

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
        segment = ManifestSegment(**data)

        seed_base = (
            int(seed) if seed is not None else int(segment.seed or 42) + 1
        )
        result = await self._synthesize_segment(segment, forced_seed=seed_base)
        opus = result.pop("opus")
        self.pack_store.write_segment(
            book_hash, content_digest, segment_id, opus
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
            vocal_tag=segment.vocalTag,
            seed=segment.seed,
            audio_file=segment.audioFile,
            duration_ms=segment.durationMs,
            pause_after_ms=segment.pauseAfterMs,
            quality_flag=segment.qualityFlag,
            quality_note=segment.qualityNote,
        )


__all__ = ["StudioWorker", "planned_segment_to_dict"]
