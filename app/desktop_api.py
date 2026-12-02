"""Desktop management routes for the InkPaper Studio PC shell.

The routes are private to the desktop client: they are mounted under
``/api/desktop`` and are expected to be protected by the desktop-secret
middleware in :mod:`app.main`.  Every runtime dependency is read lazily from
``request.app.state`` so configuration hot-reloads are picked up immediately.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import io
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import segno
from fastapi import APIRouter, Body, HTTPException, Request

from .config import (
    StudioConfig,
    apply_config_update,
    default_config_path,
    mask_secret,
    masked_config_dict,
    resolve_workspace_dir,
    save_config,
)
from .net_utils import detect_lan_ips
from .pipeline.audio_post import SAMPLE_RATE, pcm_to_wav_bytes, strip_wav_header_if_needed
from .pipeline.exporter import ExportCancelledError, export_book_audio
from .pipeline.importer import parse_local_book
from .pipeline.splitter import compute_content_digest
from .pipeline.worker import StudioWorker
from .providers.base import TtsProvider
from .store.cast_store import CastStore
from .store.pack_store import ActiveChapterError, PackStore
from .store.voice_store import VoiceStore
from .task_manager import DesktopTaskManager, TaskCancelledError, TaskContext
from scripts.bake_default_voices import DEFAULT_VOICES, find_voice
from scripts.clean_dirty_casts import clean_casts_directory

_LOCAL_ENGINE_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ENGINE_ACTIONS = frozenset({"start", "stop", "restart"})
_EXPORT_FORMATS = frozenset({"mp3", "m4b"})
_QR_DARK = "#1B1B18"
_QR_LIGHT = "#FFFFFF"
_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{4,}")


# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------
def _config(state: Any) -> StudioConfig:
    return state.config


def _config_path(state: Any) -> Path:
    raw = getattr(state, "config_path", None)
    return Path(raw).expanduser() if raw else default_config_path()


def _supervisor(request: Request) -> Any:
    return getattr(request.app.state, "supervisor", None)


def _is_remote_mode(config: StudioConfig) -> bool:
    if str(config.tts_provider or "").strip().lower() != "breeze-cpp":
        return True
    host = urlparse(config.breeze_server_url or "").hostname
    return host not in _LOCAL_ENGINE_HOSTS


def _redact(text: str, *secrets_to_hide: str) -> str:
    result = str(text)
    for value in secrets_to_hide:
        if value:
            result = result.replace(value, "***")
    return _SECRET_RE.sub("***", result)


def _content_type(request: Request) -> str:
    return (request.headers.get("content-type") or "").split(";")[0].strip().lower()


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _coerce_tags(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw = list(value)
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            raw = parsed if isinstance(parsed, list) else text.split(",")
        else:
            raw = text.split(",")
    else:
        raw = []
    tags: list[str] = []
    for item in raw:
        tag = str(item or "").strip()
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


async def _request_payload(request: Request) -> dict[str, Any]:
    """Decode a JSON request body, rejecting anything that is not an object."""
    try:
        payload = await request.json()
    except Exception as exc:  # noqa: BLE001 - malformed JSON is a client error
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return payload


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------
def create_desktop_router() -> APIRouter:
    """Build the router with all desktop management routes."""
    router = APIRouter(prefix="/api/desktop", tags=["desktop"])

    # ------------------------------------------------------------------
    # 1. Async tasks
    # ------------------------------------------------------------------
    @router.get("/tasks")
    async def list_tasks(request: Request, limit: int = 50) -> dict[str, Any]:
        manager: DesktopTaskManager = request.app.state.task_manager
        return {"tasks": manager.list_tasks(limit=limit)}

    @router.get("/tasks/{task_id}")
    async def get_task(request: Request, task_id: str) -> dict[str, Any]:
        manager: DesktopTaskManager = request.app.state.task_manager
        task = manager.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return task

    @router.post("/tasks/{task_id}/cancel")
    async def cancel_task(request: Request, task_id: str) -> dict[str, Any]:
        manager: DesktopTaskManager = request.app.state.task_manager
        task = manager.cancel_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return task

    # ------------------------------------------------------------------
    # 2. Engine control
    # ------------------------------------------------------------------
    @router.get("/engine/status")
    async def engine_status(request: Request) -> dict[str, Any]:
        supervisor = _supervisor(request)
        if supervisor is not None:
            return supervisor.status()
        config = _config(request.app.state)
        try:
            parallel_slots = max(1, int(config.tts_parallel_slots or 1))
        except (TypeError, ValueError):
            parallel_slots = 1
        return {
            "state": "remote" if _is_remote_mode(config) else "stopped",
            "managed": False,
            "parallel_slots": parallel_slots,
            "needs_restart_for_voices": False,
            "pid": None,
            "uptime_sec": 0.0,
            "last_error": "",
        }

    @router.post("/engine/{action}")
    async def engine_action(request: Request, action: str) -> dict[str, Any]:
        if action not in _ENGINE_ACTIONS:
            raise HTTPException(status_code=400, detail=f"Unknown engine action: {action}")
        supervisor = _supervisor(request)
        if supervisor is None:
            raise HTTPException(status_code=400, detail="Engine supervisor is unavailable")
        method = getattr(supervisor, action)
        if action in {"start", "restart"}:
            await asyncio.to_thread(method, wait=False)
        else:
            await asyncio.to_thread(method)
        return supervisor.status()

    # ------------------------------------------------------------------
    # 3. Logs
    # ------------------------------------------------------------------
    @router.get("/logs")
    async def get_logs(
        request: Request,
        channel: str = "studio",
        since: int = 0,
        limit: int = 500,
    ) -> dict[str, Any]:
        supervisor = _supervisor(request)
        if supervisor is None:
            return {"entries": [], "next_seq": since}
        return supervisor.get_logs(channel, since=since, limit=limit)

    @router.post("/logs/clear")
    async def clear_logs(request: Request, channel: str = "studio") -> dict[str, Any]:
        supervisor = _supervisor(request)
        if supervisor is not None:
            supervisor.clear_logs(channel)
        return {"cleared": True, "channel": channel}

    # ------------------------------------------------------------------
    # 4. Metrics
    # ------------------------------------------------------------------
    @router.get("/metrics")
    async def metrics(request: Request) -> dict[str, Any]:
        worker: StudioWorker = request.app.state.worker
        manager: DesktopTaskManager = request.app.state.task_manager
        data = dict(worker.get_metrics())
        data["active_tasks"] = sum(
            1
            for task in manager.list_tasks(50)
            if task.get("status") in {"queued", "running"}
        )
        return data

    # ------------------------------------------------------------------
    # 5. Config center
    # ------------------------------------------------------------------
    @router.get("/config")
    async def get_config(request: Request) -> dict[str, Any]:
        state = request.app.state
        config = _config(state)
        path = _config_path(state)
        return {
            "config": masked_config_dict(config),
            "configPath": str(path),
            "workspaceDir": str(resolve_workspace_dir(path)),
        }

    @router.put("/config")
    async def put_config(
        request: Request, payload: dict[str, Any] = Body(...)
    ) -> dict[str, Any]:
        state = request.app.state
        config = _config(state)
        path = _config_path(state)
        new_config, flags = apply_config_update(config, payload)
        save_config(new_config, path)
        for field in dataclasses.fields(StudioConfig):
            setattr(config, field.name, getattr(new_config, field.name))
        supervisor = _supervisor(request)
        if supervisor is not None:
            supervisor.update_config(config)
        return {
            "saved": True,
            "needs_engine_restart": bool(flags["needs_engine_restart"]),
            "needs_app_restart": bool(flags["needs_app_restart"]),
            "config": masked_config_dict(config),
        }

    # ------------------------------------------------------------------
    # 6. LLM connectivity test
    # ------------------------------------------------------------------
    @router.post("/llm/test")
    async def test_llm(
        request: Request, payload: dict[str, Any] | None = Body(default=None)
    ) -> dict[str, Any]:
        body = payload or {}
        config = _config(request.app.state)
        base_url = _text(body.get("llm_base_url"), config.llm_base_url)
        model = _text(body.get("llm_model"), config.llm_model)

        incoming_key = body.get("llm_api_key")
        if (
            not isinstance(incoming_key, str)
            or not incoming_key.strip()
            or incoming_key.strip() == mask_secret(config.llm_api_key)
            or "****" in incoming_key
        ):
            api_key = config.llm_api_key
        else:
            api_key = incoming_key.strip()

        if not base_url or not model:
            return {
                "ok": False,
                "latencyMs": 0,
                "model": model,
                "error": "llm_base_url and llm_model are required",
            }

        raw_timeout = body.get("llm_timeout_sec")
        try:
            timeout = float(raw_timeout if raw_timeout is not None else config.llm_timeout_sec)
        except (TypeError, ValueError):
            timeout = float(config.llm_timeout_sec or 15.0)
        timeout = min(timeout, 15.0)
        if timeout <= 0:
            timeout = min(float(config.llm_timeout_sec or 15.0), 15.0) or 15.0

        request_body = {
            "model": model,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 4,
        }
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                kwargs: dict[str, Any] = {"json": request_body}
                if headers:
                    kwargs["headers"] = headers
                response = await client.post(
                    f"{base_url.rstrip('/')}/chat/completions", **kwargs
                )
            latency_ms = int((time.perf_counter() - started) * 1000)
            if 200 <= int(response.status_code) < 300:
                return {"ok": True, "latencyMs": latency_ms, "model": model}
            detail = getattr(response, "text", "") or ""
            error = f"HTTP {response.status_code}: {detail}".strip()
            return {
                "ok": False,
                "latencyMs": latency_ms,
                "model": model,
                "error": _redact(error, api_key, config.llm_api_key)[:500],
            }
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI as a result
            latency_ms = int((time.perf_counter() - started) * 1000)
            return {
                "ok": False,
                "latencyMs": latency_ms,
                "model": model,
                "error": _redact(str(exc) or exc.__class__.__name__, api_key, config.llm_api_key),
            }

    # ------------------------------------------------------------------
    # 7. Pair info and SVG QR code
    # ------------------------------------------------------------------
    @router.get("/pair-info")
    async def pair_info(request: Request, ip: str | None = None) -> dict[str, Any]:
        config = _config(request.app.state)
        lan_ips = detect_lan_ips()
        selected_ip = ip or (lan_ips[0] if lan_ips else "127.0.0.1")
        studio_url = f"http://{selected_ip}:{config.port}"
        payload = json.dumps(
            {"url": studio_url, "token": config.studio_token},
            ensure_ascii=False,
        )
        qr = segno.make(payload)
        buffer = io.BytesIO()
        svg_options = {
            "xmldecl": False,
            "scale": 5,
            "border": 2,
            "dark": _QR_DARK,
            "light": _QR_LIGHT,
        }
        # ``segno`` exposes ``save(kind="svg")``; some versions also ship the
        # historical ``svg()`` helper, so prefer it when available.
        svg_writer = getattr(qr, "svg", None)
        if callable(svg_writer):
            svg_writer(buffer, **svg_options)
        else:
            qr.save(buffer, kind="svg", **svg_options)
        raw_svg = buffer.getvalue()
        svg_str = (
            raw_svg.decode("utf-8")
            if isinstance(raw_svg, (bytes, bytearray))
            else str(raw_svg)
        )
        return {
            "lanIps": lan_ips,
            "selectedIp": selected_ip,
            "port": config.port,
            "studioUrl": studio_url,
            "hasToken": bool((config.studio_token or "").strip()),
            "token": config.studio_token,
            "qrSvg": svg_str,
        }

    # ------------------------------------------------------------------
    # 8. Local book import
    # ------------------------------------------------------------------
    @router.post("/books/parse-local")
    async def parse_local(request: Request) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        try:
            if _content_type(request) == "multipart/form-data":
                form = await request.form()
                upload = form.get("file")
                if upload is None or not hasattr(upload, "read"):
                    raise HTTPException(status_code=400, detail="file upload is required")
                raw = await upload.read()
                filename = _text(getattr(upload, "filename", ""), "book.txt")
                chapter_regex = _text(form.get("chapterRegex"), "") or None
                parsed = parse_local_book(
                    file_bytes=raw,
                    filename=filename,
                    chapter_regex=chapter_regex,
                )
            else:
                body = await _request_payload(request)
                file_path = _text(body.get("filePath"))
                if not file_path:
                    raise HTTPException(status_code=400, detail="filePath is required")
                chapter_regex = _text(body.get("chapterRegex"), "") or None
                parsed = parse_local_book(file_path, chapter_regex=chapter_regex)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc) or "File not found") from exc

        existing = {
            str(row.get("content_digest") or ""): row.get("status")
            for row in pack_store.get_book_chapters(parsed["bookHash"])
        }
        for chapter in parsed.get("chapters") or []:
            chapter["existingStatus"] = existing.get(chapter.get("contentDigest"))
        return parsed

    @router.post("/books/import-enqueue")
    async def import_enqueue(
        request: Request, payload: dict[str, Any] = Body(...)
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        worker: StudioWorker = state.worker

        book_url = _text(payload.get("bookUrl"))
        if not book_url:
            raise HTTPException(status_code=400, detail="bookUrl is required")
        chapters = payload.get("chapters")
        if not isinstance(chapters, list) or not chapters:
            raise HTTPException(status_code=400, detail="chapters must not be empty")
        book_title = _text(payload.get("bookTitle"))

        try:
            provided_hash = _text(payload.get("bookHash"))
            book_hash = (
                pack_store.validate_book_hash(provided_hash)
                if provided_hash
                else hashlib.md5(book_url.encode("utf-8")).hexdigest()
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        skip_ready = _coerce_bool(payload.get("skipReady"), default=True)
        existing = {
            str(row.get("content_digest") or ""): row.get("status")
            for row in pack_store.get_book_chapters(book_hash)
        }

        entries: list[dict[str, Any]] = []
        skipped_ready = 0
        try:
            for index, chapter in enumerate(chapters):
                if not isinstance(chapter, dict):
                    raise HTTPException(
                        status_code=400, detail="Each chapter must be an object"
                    )
                chapter_title = _text(chapter.get("chapterTitle"))
                paragraphs = chapter.get("paragraphs") or []
                if not isinstance(paragraphs, list):
                    raise HTTPException(
                        status_code=400, detail="chapter.paragraphs must be a list"
                    )
                chapter_index = (
                    int(chapter["chapterIndex"])
                    if chapter.get("chapterIndex") is not None
                    else index
                )
                chapter_url = _text(chapter.get("chapterUrl"))
                digest = _text(chapter.get("contentDigest")).lower()
                includes_title = chapter.get("includesTitle")
                if digest:
                    digest = pack_store.validate_content_digest(digest)
                    if includes_title is None:
                        _, includes_title = compute_content_digest(
                            paragraphs, chapter_title
                        )
                else:
                    digest, computed_includes_title = compute_content_digest(
                        paragraphs, chapter_title
                    )
                    if includes_title is None:
                        includes_title = computed_includes_title
                if skip_ready and existing.get(digest) == "ready":
                    skipped_ready += 1
                    continue
                pack_store.save_source(
                    book_hash,
                    digest,
                    {
                        "schemaVersion": 2,
                        "bookUrl": book_url,
                        "bookTitle": book_title,
                        "bookHash": book_hash,
                        "chapterUrl": chapter_url,
                        "chapterIndex": chapter_index,
                        "chapterTitle": chapter_title,
                        "paragraphs": paragraphs,
                        "contentDigest": digest,
                        "includesTitle": bool(includes_title),
                        "stylePreset": "default",
                        "dramaMode": "ai_director",
                        "narratorVoiceId": "",
                        "narratorVoiceName": "",
                        "pronunciationMap": {},
                        "defaultVoices": {},
                        "cast": [],
                    },
                )
                entries.append(
                    {
                        "contentDigest": digest,
                        "chapterIndex": chapter_index,
                        "chapterUrl": chapter_url,
                        "chapterTitle": chapter_title,
                    }
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = f"job_{int(time.time())}_{secrets.token_hex(3)}"
        pack_store.upsert_job_and_chapters(
            job_id, book_hash, book_url, entries, book_title
        )
        worker.notify()
        return {
            "jobId": job_id,
            "bookHash": book_hash,
            "bookUrl": book_url,
            "enqueued": len(entries),
            "skippedReady": skipped_ready,
            "total": len(chapters),
        }

    # ------------------------------------------------------------------
    # 9. Disk / space management
    # ------------------------------------------------------------------
    @router.delete("/books/{book_hash}")
    async def delete_book(
        request: Request, book_hash: str, deleteCast: bool = False
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        cast_store: CastStore = state.cast_store
        try:
            freed = pack_store.delete_book(book_hash)
        except ActiveChapterError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        book_hash = book_hash.strip().lower()
        if deleteCast:
            cast_path = cast_store.cast_path(book_hash)
            if cast_path.is_file():
                cast_path.unlink()
        return {"deleted": True, "bookHash": book_hash, "freedBytes": freed}

    @router.delete("/packs/{book_hash}/{content_digest}")
    async def delete_pack(
        request: Request, book_hash: str, content_digest: str
    ) -> dict[str, Any]:
        pack_store: PackStore = request.app.state.pack_store
        try:
            freed = pack_store.delete_pack(book_hash, content_digest)
        except ActiveChapterError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "deleted": True,
            "bookHash": book_hash.strip().lower(),
            "contentDigest": content_digest.strip().lower(),
            "freedBytes": freed,
        }

    # ------------------------------------------------------------------
    # 10. Export MP3 / M4B
    # ------------------------------------------------------------------
    @router.post("/books/{book_hash}/export")
    async def export_book(
        request: Request,
        book_hash: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        config: StudioConfig = state.config
        manager: DesktopTaskManager = state.task_manager
        body = payload or {}
        try:
            book_hash = pack_store.validate_book_hash(book_hash)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        fmt = _text(body.get("format"), "mp3").lower()
        if fmt not in _EXPORT_FORMATS:
            raise HTTPException(
                status_code=400, detail=f"Unsupported export format: {fmt!r}"
            )
        content_digests = body.get("contentDigests")
        if content_digests is not None and not isinstance(content_digests, list):
            raise HTTPException(
                status_code=400, detail="contentDigests must be a list"
            )
        output_dir = _text(body.get("outputDir"), "") or None
        bitrate = _text(body.get("bitrate"), config.mp3_bitrate)

        async def runner(ctx: TaskContext) -> dict[str, Any]:
            try:
                return await asyncio.to_thread(
                    export_book_audio,
                    pack_store,
                    book_hash,
                    fmt=fmt,
                    content_digests=content_digests,
                    output_dir=output_dir,
                    ffmpeg_bin=config.ffmpeg_bin,
                    bitrate=bitrate,
                    on_progress=lambda current, total, message: ctx.update(
                        current=current, total=total, message=message
                    ),
                    is_cancelled=ctx.is_cancelled,
                )
            except ExportCancelledError as exc:
                raise TaskCancelledError(str(exc)) from exc

        return manager.submit(
            "export_audio",
            runner,
            exclusive_inference=False,
            message=f"Exporting {fmt.upper()}",
        )

    # ------------------------------------------------------------------
    # 11. Batch segment regeneration
    # ------------------------------------------------------------------
    @router.post("/packs/{book_hash}/{content_digest}/batch-regen")
    async def batch_regen(
        request: Request,
        book_hash: str,
        content_digest: str,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        worker: StudioWorker = state.worker
        manager: DesktopTaskManager = state.task_manager
        try:
            book_hash = pack_store.validate_book_hash(book_hash)
            content_digest = pack_store.validate_content_digest(content_digest)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        raw_segment_ids = payload.get("segmentIds")
        if not isinstance(raw_segment_ids, list) or not raw_segment_ids:
            raise HTTPException(
                status_code=400, detail="segmentIds must not be empty"
            )
        segment_ids = [_text(segment_id) for segment_id in raw_segment_ids]
        segment_ids = [segment_id for segment_id in segment_ids if segment_id]
        if not segment_ids:
            raise HTTPException(
                status_code=400, detail="segmentIds must not be empty"
            )
        if pack_store.load_manifest(book_hash, content_digest) is None:
            raise HTTPException(status_code=404, detail="Manifest not found")

        speaker = payload.get("speaker")
        voice_id = payload.get("voiceId")
        emotion = payload.get("emotion")

        async def runner(ctx: TaskContext) -> dict[str, Any]:
            latest_pack_version = 0
            regenerated = 0
            total = len(segment_ids)
            for index, segment_id in enumerate(segment_ids):
                ctx.check_cancelled()
                result = await worker.regenerate_segment(
                    book_hash=book_hash,
                    content_digest=content_digest,
                    segment_id=segment_id,
                    speaker=speaker,
                    voice_id=voice_id,
                    emotion=emotion,
                )
                latest_pack_version = int(
                    (result or {}).get("packVersion") or latest_pack_version
                )
                regenerated += 1
                ctx.update(
                    current=index + 1,
                    total=total,
                    message=f"Regenerated segment {segment_id}",
                )
            return {
                "bookHash": book_hash,
                "contentDigest": content_digest,
                "regenerated": regenerated,
                "packVersion": latest_pack_version,
            }

        return manager.submit(
            "batch_regen",
            runner,
            exclusive_inference=True,
            total=len(segment_ids),
            message="Batch regenerating segments",
        )

    # ------------------------------------------------------------------
    # 12. Cast-wide regeneration
    # ------------------------------------------------------------------
    @router.post("/books/{book_hash}/cast/{character_name}/regen-all")
    async def cast_regen_all(
        request: Request,
        book_hash: str,
        character_name: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        state = request.app.state
        pack_store: PackStore = state.pack_store
        cast_store: CastStore = state.cast_store
        worker: StudioWorker = state.worker
        manager: DesktopTaskManager = state.task_manager
        body = payload or {}
        try:
            book_hash = pack_store.validate_book_hash(book_hash)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        character_name = _text(character_name)
        if not character_name:
            raise HTTPException(status_code=400, detail="character_name is required")

        voice_id = _text(body.get("voiceId"))
        if not voice_id:
            for entry in cast_store.load_cast(book_hash):
                if entry.name == character_name or character_name in entry.aliases:
                    voice_id = _text(entry.voice_id)
                    break
        if not voice_id:
            raise HTTPException(
                status_code=400,
                detail=f"No voice bound to character: {character_name}",
            )

        raw_digests = body.get("contentDigests")
        wanted = (
            {_text(digest).lower() for digest in raw_digests if _text(digest)}
            if isinstance(raw_digests, list) and raw_digests
            else None
        )
        targets: list[tuple[str, str]] = []
        for row in pack_store.get_book_chapters(book_hash):
            if str(row.get("status") or "") != "ready":
                continue
            digest = _text(row.get("content_digest")).lower()
            if wanted is not None and digest not in wanted:
                continue
            manifest = pack_store.load_manifest(book_hash, digest)
            if not isinstance(manifest, dict):
                continue
            for segment in manifest.get("segments") or []:
                if not isinstance(segment, dict):
                    continue
                if str(segment.get("speaker") or "") != character_name:
                    continue
                segment_id = _text(
                    segment.get("segmentId") or segment.get("segment_id")
                )
                if segment_id:
                    targets.append((digest, segment_id))

        async def runner(ctx: TaskContext) -> dict[str, Any]:
            latest_pack_version = 0
            regenerated = 0
            total = len(targets)
            for index, (digest, segment_id) in enumerate(targets):
                ctx.check_cancelled()
                result = await worker.regenerate_segment(
                    book_hash=book_hash,
                    content_digest=digest,
                    segment_id=segment_id,
                    speaker=character_name,
                    voice_id=voice_id,
                    emotion=None,
                )
                latest_pack_version = int(
                    (result or {}).get("packVersion") or latest_pack_version
                )
                regenerated += 1
                ctx.update(
                    current=index + 1,
                    total=total,
                    message=f"Regenerated {character_name} segment {segment_id}",
                )
            return {
                "bookHash": book_hash,
                "character": character_name,
                "voiceId": voice_id,
                "regenerated": regenerated,
                "packVersion": latest_pack_version,
            }

        return manager.submit(
            "cast_regen_all",
            runner,
            exclusive_inference=True,
            total=len(targets),
            message=f"Regenerating cast: {character_name}",
        )

    # ------------------------------------------------------------------
    # 13. Cast dirty-data audit / clean
    # ------------------------------------------------------------------
    @router.get("/casts/audit")
    async def audit_casts(request: Request) -> dict[str, Any]:
        state = request.app.state
        cast_store: CastStore = state.cast_store
        voice_store: VoiceStore = state.voice_store
        changes = clean_casts_directory(
            cast_store.casts_dir,
            apply=False,
            voices_meta=voice_store.catalog_path,
        )
        return {
            "totalFiles": len(changes),
            "issuesCount": sum(len(values) for values in changes.values()),
            "items": [
                {"file": path.name, "changes": values}
                for path, values in sorted(changes.items())
            ],
        }

    @router.post("/casts/clean")
    async def clean_casts(request: Request) -> dict[str, Any]:
        state = request.app.state
        cast_store: CastStore = state.cast_store
        voice_store: VoiceStore = state.voice_store
        changes = clean_casts_directory(
            cast_store.casts_dir,
            apply=True,
            voices_meta=voice_store.catalog_path,
        )
        return {
            "cleaned": True,
            "totalFiles": len(changes),
            "changesCount": sum(len(values) for values in changes.values()),
            "items": [
                {"file": path.name, "changes": values}
                for path, values in sorted(changes.items())
            ],
        }

    # ------------------------------------------------------------------
    # 14. Standard voices status / async bake
    # ------------------------------------------------------------------
    @router.get("/voices/defaults")
    async def default_voices(request: Request) -> dict[str, Any]:
        state = request.app.state
        voice_store: VoiceStore = state.voice_store
        provider: TtsProvider = state.provider

        merged: list[dict[str, Any]] = [
            dict(entry) for entry in voice_store.load_catalog()
        ]
        try:
            server_voices = await asyncio.wait_for(provider.list_voices(), timeout=1.0)
        except Exception:  # noqa: BLE001 - status view must never block/fail
            server_voices = []
        if isinstance(server_voices, list):
            merged.extend(
                dict(entry) for entry in server_voices if isinstance(entry, dict)
            )

        voices: list[dict[str, Any]] = []
        ready_count = 0
        for preset in DEFAULT_VOICES:
            existing = find_voice(merged, preset)
            ready = existing is not None
            ready_count += int(ready)
            voices.append(
                {
                    "voiceId": preset.voice_id,
                    "name": preset.name,
                    "gender": preset.gender,
                    "age": preset.age,
                    "description": preset.description,
                    "seed": preset.seed,
                    "sampleText": preset.sample_text,
                    "tags": list(preset.tags),
                    "isNarrator": preset.is_narrator,
                    "ready": ready,
                    "existingVoiceId": (
                        _text(existing.get("voice_id")) if existing else ""
                    ),
                }
            )
        return {
            "total": len(DEFAULT_VOICES),
            "readyCount": ready_count,
            "voices": voices,
        }

    @router.post("/voices/defaults/bake")
    async def bake_default_voices(
        request: Request, payload: dict[str, Any] | None = Body(default=None)
    ) -> dict[str, Any]:
        state = request.app.state
        provider: TtsProvider = state.provider
        voice_store: VoiceStore = state.voice_store
        config: StudioConfig = state.config
        manager: DesktopTaskManager = state.task_manager
        supervisor = _supervisor(request)
        body = payload or {}

        requested = body.get("voiceIds")
        if isinstance(requested, list) and requested:
            wanted = {_text(voice_id) for voice_id in requested if _text(voice_id)}
            selected = [
                preset for preset in DEFAULT_VOICES if preset.voice_id in wanted
            ]
        else:
            selected = list(DEFAULT_VOICES)
        force = _coerce_bool(body.get("force"), default=False)

        async def runner(ctx: TaskContext) -> dict[str, Any]:
            known = [dict(entry) for entry in voice_store.load_catalog()]
            baked = 0
            skipped = 0
            total = len(selected)
            for index, preset in enumerate(selected):
                ctx.check_cancelled()
                if not force and find_voice(known, preset) is not None:
                    skipped += 1
                    ctx.update(
                        current=index + 1,
                        total=total,
                        message=f"Skipped existing voice: {preset.name}",
                    )
                    continue
                raw = await provider.synthesize_design_pcm(
                    text=preset.sample_text,
                    voice_description=preset.description,
                    cfg_scale=config.default_design_cfg,
                    seed=preset.seed,
                )
                pcm, rate = strip_wav_header_if_needed(raw, SAMPLE_RATE)
                wav = pcm_to_wav_bytes(pcm, rate)
                voice_id = (
                    preset.voice_id
                    if voice_store.is_safe_voice_id(preset.voice_id)
                    else voice_store.generate_char_voice_id()
                )
                registered = await provider.register_voice(
                    name=preset.name,
                    ref_audio_wav=wav,
                    ref_text=preset.sample_text,
                    description=preset.description,
                    metadata={
                        "voice_id": voice_id,
                        "voice_type": "personal",
                        "gender": preset.gender,
                        "age": preset.age,
                        "cfg_scale": str(config.default_design_cfg),
                        "seed": str(preset.seed),
                    },
                )
                upstream_id = _text(
                    (registered or {}).get("voice_id")
                    or (registered or {}).get("id")
                )
                if upstream_id and voice_store.is_safe_voice_id(upstream_id):
                    voice_id = upstream_id
                saved = voice_store.save_voice_metadata(
                    voice_id=voice_id,
                    name=preset.name,
                    description=preset.description,
                    voice_type="personal",
                    gender=preset.gender,
                    age=preset.age,
                    sample_text=preset.sample_text,
                    tags=list(preset.tags),
                    is_narrator=preset.is_narrator,
                )
                known.append(dict(saved))
                baked += 1
                ctx.update(
                    current=index + 1,
                    total=total,
                    message=f"Baked voice: {preset.name}",
                )
            if baked and supervisor is not None:
                supervisor.mark_voices_changed()
            return {
                "total": total,
                "baked": baked,
                "skipped": skipped,
                "voiceIds": [preset.voice_id for preset in selected],
            }

        return manager.submit(
            "bake_voices",
            runner,
            exclusive_inference=True,
            total=len(selected),
            message="Baking default voices",
        )

    # ------------------------------------------------------------------
    # 15. Personal voice clone / custom voice delete
    # ------------------------------------------------------------------
    @router.post("/voices/clone")
    async def clone_voice(request: Request) -> dict[str, Any]:
        state = request.app.state
        provider: TtsProvider = state.provider
        voice_store: VoiceStore = state.voice_store
        supervisor = _supervisor(request)

        if _content_type(request) == "multipart/form-data":
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise HTTPException(status_code=400, detail="file upload is required")
            wav_bytes = await upload.read()
            name = _text(form.get("name"))
            ref_text = _text(form.get("refText") or form.get("ref_text"))
            voice_id = _text(form.get("voiceId") or form.get("voice_id"))
            description = _text(form.get("description"))
            gender = _text(form.get("gender"), "U")
            age = _text(form.get("age"), "adult")
            tags = _coerce_tags(form.get("tags"))
            is_narrator = _coerce_bool(form.get("isNarrator") or form.get("is_narrator"))
            if not wav_bytes:
                raise HTTPException(status_code=400, detail="WAV file is empty")
        else:
            body = await _request_payload(request)
            name = _text(body.get("name"))
            ref_text = _text(body.get("refText"))
            voice_id = _text(body.get("voiceId"))
            description = _text(body.get("description"))
            gender = _text(body.get("gender"), "U")
            age = _text(body.get("age"), "adult")
            tags = _coerce_tags(body.get("tags"))
            is_narrator = _coerce_bool(body.get("isNarrator"))
            wav_path = _text(body.get("wavPath"))
            if not wav_path:
                raise HTTPException(status_code=400, detail="wavPath is required")
            try:
                wav_bytes = Path(wav_path).expanduser().read_bytes()
            except FileNotFoundError as exc:
                raise HTTPException(
                    status_code=400, detail=f"WAV file not found: {wav_path}"
                ) from exc
            except OSError as exc:
                raise HTTPException(
                    status_code=400, detail=f"Unable to read WAV file: {exc}"
                ) from exc
            if not wav_bytes:
                raise HTTPException(status_code=400, detail="WAV file is empty")

        if not name:
            raise HTTPException(status_code=400, detail="name is required")
        if not ref_text:
            raise HTTPException(status_code=400, detail="refText is required")
        if not wav_bytes:
            raise HTTPException(status_code=400, detail="WAV file is empty")

        final_voice_id = (
            voice_id if voice_store.is_safe_voice_id(voice_id) else ""
        ) or voice_store.generate_char_voice_id()
        try:
            registered = await provider.register_voice(
                name=name,
                ref_audio_wav=wav_bytes,
                ref_text=ref_text,
                description=description,
                metadata={
                    "voice_id": final_voice_id,
                    "voice_type": "personal",
                    "gender": gender,
                    "age": age,
                },
            )
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - upstream failure
            raise HTTPException(
                status_code=502, detail=f"Voice registration failed: {exc}"
            ) from exc

        upstream_id = _text(
            (registered or {}).get("voice_id") or (registered or {}).get("id")
        )
        if upstream_id and voice_store.is_safe_voice_id(upstream_id):
            final_voice_id = upstream_id

        voice_store.save_voice_metadata(
            voice_id=final_voice_id,
            name=name,
            description=description,
            voice_type="personal",
            gender=gender,
            age=age,
            sample_text=ref_text,
            tags=tags,
            is_narrator=is_narrator,
        )
        if supervisor is not None:
            supervisor.mark_voices_changed()
        return {
            "saved": True,
            "voice_id": final_voice_id,
            "name": name,
            "needs_engine_restart": True,
        }

    @router.delete("/voices/{voice_id}")
    async def delete_voice(request: Request, voice_id: str) -> dict[str, Any]:
        voice_store: VoiceStore = request.app.state.voice_store
        supervisor = _supervisor(request)
        try:
            removed = voice_store.delete_voice(voice_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not removed:
            raise HTTPException(status_code=404, detail="Voice not found")
        if supervisor is not None:
            supervisor.mark_voices_changed()
        return {
            "deleted": True,
            "voice_id": voice_id,
            "needs_engine_restart": True,
        }

    return router


__all__ = ["create_desktop_router"]
