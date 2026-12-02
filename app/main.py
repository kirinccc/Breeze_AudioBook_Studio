"""FastAPI application factory for the Breeze Studio bridge service."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import __version__
from .config import StudioConfig, load_config
from .net_utils import detect_lan_ips
from .pipeline.audio_post import (
    SAMPLE_RATE,
    encode_pcm_to_mp3,
    generate_silence_opus,
    pcm_to_wav_bytes,
    postprocess_pcm_to_opus,
    strip_wav_header_if_needed,
)
from .pipeline.splitter import compute_content_digest
from .pipeline.worker import StudioWorker
from .providers.base import TtsProvider
from .providers.breeze_cpp import BreezeCppProvider, RealtimePriorityGate
from .providers.openai_compat import OpenAiCompatProvider
from .schemas import (
    BookCastPayload,
    BookChaptersStatusResponse,
    BookSummaryItem,
    CastAliasMergeRequest,
    ChapterStatusItem,
    JobSubmitResponse,
    SegmentRegenRequest,
    SegmentRegenResponse,
    StudioJobSubmitRequest,
    TtsStreamRequest,
    VoiceBakeRequest,
    VoiceDesignRequest,
    VoiceSaveRequest,
    VoicesResponse,
)
from .store.cast_store import CastStore
from .store.pack_store import PackStore
from .store.voice_store import VoiceStore

logger = logging.getLogger("breeze_studio")

_AUTH_EXEMPT_PATHS = {"/", "/health"}


def _etag_matches(if_none_match: str, etag: str) -> bool:
    """Weak comparison of an ``If-None-Match`` header against one ETag."""
    for token in (if_none_match or "").split(","):
        candidate = token.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate in {etag, "*"}:
            return True
    return False


def _chapter_item(row: dict[str, Any]) -> ChapterStatusItem:
    return ChapterStatusItem(
        contentDigest=str(row.get("content_digest") or ""),
        chapterIndex=int(row.get("chapter_index") or 0),
        chapterUrl=str(row.get("chapter_url") or ""),
        chapterTitle=str(row.get("chapter_title") or ""),
        status=str(row.get("status") or "pending"),
        progress=float(row.get("progress") or 0.0),
        totalSegments=int(row.get("total_segments") or 0),
        completedSegments=int(row.get("completed_segments") or 0),
        packVersion=int(row.get("pack_version") or 0),
        warnCount=int(row.get("warn_count") or 0),
        errorMessage=str(row.get("error_message") or ""),
        updatedAt=float(row.get("updated_at") or 0.0),
    )


_COMPAT_PROVIDER_ALIASES = {
    "openai-compat",
    "openai_compat",
    "compat",
    "cosyvoice",
    "indextts2",
}


def build_tts_provider(config: StudioConfig) -> TtsProvider:
    """Create the TTS provider selected by ``config.tts_provider``."""
    name = config.tts_provider.strip().lower()
    if name in _COMPAT_PROVIDER_ALIASES:
        return OpenAiCompatProvider(
            base_url=config.compat_tts_base_url or config.breeze_server_url,
            api_key=config.compat_tts_api_key,
            model=config.compat_tts_model,
            response_format=config.compat_tts_format,
            ffmpeg_bin=config.ffmpeg_bin,
            provider_name=name,
        )
    return BreezeCppProvider(
        config.breeze_server_url,
        default_dialogue_cfg=config.default_dialogue_cfg,
        default_design_cfg=config.default_design_cfg,
    )


def create_app(
    config: StudioConfig | None = None,
    provider: TtsProvider | None = None,
    start_worker: bool = True,
) -> FastAPI:
    """Build the FastAPI app. Injecting ``provider`` makes tests hermetic."""
    studio_config = config or load_config()
    owns_provider = provider is None
    tts_provider: TtsProvider = provider or build_tts_provider(studio_config)
    voice_store = VoiceStore(
        studio_config.resolved_voices_dir(), studio_config.resolved_seed_wavs_dir()
    )
    gate = RealtimePriorityGate()
    pack_store = PackStore(studio_config.resolved_data_dir())
    cast_store = CastStore(pack_store.data_dir)
    studio_worker = StudioWorker(
        pack_store,
        tts_provider,
        voice_store,
        gate,
        studio_config,
        cast_store=cast_store,
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        if start_worker:
            await studio_worker.start()
        try:
            yield
        finally:
            if start_worker:
                await studio_worker.stop()
            # Only close the client this app created; an injected provider stays
            # owned by its caller (handy for tests that reuse one).
            if owns_provider:
                active_provider = getattr(application.state, "provider", None)
                if active_provider is not None:
                    try:
                        await active_provider.close()
                    except Exception:  # pragma: no cover - shutdown best effort
                        logger.warning("Failed to close TTS provider", exc_info=True)

    app = FastAPI(
        title="Breeze Studio",
        version=__version__,
        description="PC bridge between Inkpaper and Breeze-TTS-2.cpp",
        lifespan=lifespan,
    )
    app.state.config = studio_config
    app.state.provider = tts_provider
    app.state.voice_store = voice_store
    app.state.gate = gate
    app.state.pack_store = pack_store
    app.state.cast_store = cast_store
    app.state.worker = studio_worker
    silence_cache: dict[int, bytes] = {}
    app.state.silence_cache = silence_cache

    # Authentication runs before routes but inside CORS (added last below).
    @app.middleware("http")
    async def studio_token_guard(request: Request, call_next: Any) -> Any:
        token = (studio_config.studio_token or "").strip()
        if not token:
            return await call_next(request)
        if request.method in {"GET", "HEAD"} and request.url.path in _AUTH_EXEMPT_PATHS:
            return await call_next(request)
        if request.method == "OPTIONS":
            return await call_next(request)
        provided = request.headers.get("x-studio-token") or request.headers.get(
            "xi-api-key"
        ) or ""
        if not secrets.compare_digest(provided, token):
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid or missing studio token"},
            )
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["generated-voice-id", "x-generated-voice-id"],
    )

    def _bad_gateway(action: str, exc: Exception) -> HTTPException:
        logger.warning("%s failed: %s", action, exc)
        return HTTPException(status_code=502, detail=f"Upstream {action} failed: {exc}")

    def _valid_voice_ids() -> set[str] | None:
        """Catalog voice ids, or ``None`` when validation is unavailable."""
        try:
            entries = voice_store.load_catalog()
        except Exception:  # pragma: no cover - catalog is best effort
            return None
        ids = {
            str(entry.get("voice_id") or entry.get("voiceId") or "").strip()
            for entry in entries
            if isinstance(entry, dict)
        }
        ids.discard("")
        return ids or None

    def _book_cast_payload(
        book_hash: str,
        cast: list[Any] | None = None,
        fallback_book_url: str = "",
    ) -> BookCastPayload:
        normalized = cast_store.validate_book_hash(book_hash)
        book = pack_store.get_book(normalized) or {}
        book_url = str(book.get("book_url") or fallback_book_url or "")
        return BookCastPayload(
            bookHash=normalized,
            bookUrl=book_url,
            cast=cast if cast is not None else cast_store.load_cast(normalized),
            pronunciationMap=cast_store.load_pronunciation(normalized),
        )

    @app.get("/")
    async def root(request: Request) -> Any:
        accept = (request.headers.get("accept") or "").lower()
        index_path = Path(__file__).resolve().parent / "web" / "index.html"
        if index_path.is_file() and (
            "application/json" not in accept or "text/html" in accept
        ):
            try:
                return HTMLResponse(index_path.read_text(encoding="utf-8"))
            except OSError:  # pragma: no cover - fall back to the JSON summary
                logger.warning("Failed to read web/index.html", exc_info=True)
        return {
            "service": "breeze-studio",
            "version": __version__,
            "status": "ok",
            "provider": tts_provider.provider_name,
            "routes": [
                "GET /health",
                "GET /v1/voices",
                "POST /v1/text-to-speech/{voice_id}/stream",
                "POST /v1/voice-previews/design/stream",
                "POST /v1/voice-previews/{generated_id}/save",
                "POST /api/studio/voices/bake",
                "POST /api/studio/jobs",
                "GET /api/studio/books/{book_hash}/chapters",
                "GET /api/studio/packs/{book_hash}/{content_digest}.zip",
                "GET /api/studio/packs/{book_hash}/{content_digest}/manifest",
                "GET /api/studio/packs/{book_hash}/{content_digest}/segments/{segment_id}.opus",
                "GET /api/studio/silence/{duration_ms}.opus",
            ],
        }

    @app.get("/health")
    async def health() -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "ok",
            "service": "breeze-studio",
            "version": __version__,
            "provider": tts_provider.provider_name,
            "breeze_server_url": studio_config.breeze_server_url,
            "voice_count": 0,
            "lan_ips": detect_lan_ips(),
        }
        try:
            payload["studio"] = pack_store.queue_counts()
        except Exception as exc:  # pragma: no cover - health must never fail
            payload["studio"] = {"error": str(exc)}
        try:
            payload["upstream"] = await tts_provider.health()
        except Exception as exc:
            payload["upstream"] = {"status": "unavailable", "error": str(exc)}
        try:
            server_voices = await tts_provider.list_voices()
            payload["voice_count"] = len(
                voice_store.merge_with_server_voices(server_voices)
            )
        except Exception as exc:
            payload["voice_count"] = len(voice_store.load_catalog())
            payload.setdefault("warnings", []).append(f"voice list unavailable: {exc}")
        return payload

    @app.get("/v1/voices", response_model=VoicesResponse)
    async def list_voices(
        search: str | None = Query(default=None),
        voice_type: str | None = Query(default=None),
        page_size: int | None = Query(default=None),
    ) -> VoicesResponse:
        try:
            server_voices = await tts_provider.list_voices()
        except Exception as exc:
            raise _bad_gateway("voice listing", exc) from exc
        profiles = voice_store.merge_with_server_voices(
            server_voices, search=search, voice_type=voice_type, page_size=page_size
        )
        return VoicesResponse(voices=profiles)

    @app.post("/v1/text-to-speech/{voice_id}/stream")
    async def text_to_speech_stream(
        voice_id: str,
        payload: TtsStreamRequest,
        output_format: str | None = Query(default=None),
    ) -> Response:
        fmt = (output_format or "opus").strip().lower()
        target = "mp3" if fmt in {"mp3", "mpeg"} else "opus"
        instruction = payload.instructions or ""
        guidance = (
            payload.voice_settings.guidance_scale if payload.voice_settings else None
        )
        try:
            async with gate.hold():
                pcm = await tts_provider.synthesize_pcm(
                    text=payload.text,
                    voice_id=voice_id,
                    instruction=instruction,
                    cfg_scale=guidance,
                    seed=payload.seed,
                )
        except Exception as exc:
            raise _bad_gateway("speech synthesis", exc) from exc

        try:
            if target == "mp3":
                audio = await asyncio.to_thread(
                    encode_pcm_to_mp3,
                    pcm,
                    SAMPLE_RATE,
                    studio_config.mp3_bitrate,
                    studio_config.ffmpeg_bin,
                )
                media_type = "audio/mpeg"
            else:
                audio = await asyncio.to_thread(
                    postprocess_pcm_to_opus,
                    pcm,
                    SAMPLE_RATE,
                    studio_config.opus_bitrate,
                    studio_config.ffmpeg_bin,
                    compression_level=studio_config.opus_compression_level,
                )
                media_type = "audio/ogg"
        except Exception as exc:
            logger.exception("Audio postprocessing failed")
            raise HTTPException(
                status_code=500, detail=f"Audio postprocessing failed: {exc}"
            ) from exc
        return Response(
            content=audio, media_type=media_type, headers={"Cache-Control": "no-store"}
        )

    @app.post("/v1/voice-previews/design/stream")
    async def design_preview_stream(payload: VoiceDesignRequest) -> Response:
        try:
            raw = await tts_provider.synthesize_design_pcm(
                text=payload.text,
                voice_description=payload.voice_description,
                cfg_scale=payload.guidance_scale,
                seed=payload.seed,
            )
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except Exception as exc:
            raise _bad_gateway("voice design", exc) from exc

        pcm, rate = strip_wav_header_if_needed(raw, SAMPLE_RATE)
        wav = pcm_to_wav_bytes(pcm, rate)
        generated_id = voice_store.create_preview(
            wav,
            transcript=payload.text,
            metadata={
                "voice_description": payload.voice_description,
                "guidance_scale": payload.guidance_scale,
                "seed": payload.seed,
            },
        )
        headers = {
            "generated-voice-id": generated_id,
            "x-generated-voice-id": generated_id,
        }
        return Response(content=wav, media_type="audio/wav", headers=headers)

    @app.post("/v1/voice-previews/{generated_id}/save")
    async def save_design_preview(
        generated_id: str, payload: VoiceSaveRequest
    ) -> dict[str, Any]:
        try:
            wav, info = voice_store.read_preview(generated_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid preview id") from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Preview not found") from exc

        metadata = info.get("metadata") or {}
        description = payload.description or str(metadata.get("voice_description") or "")
        ref_text = str(info.get("transcript") or "")
        char_voice_id = voice_store.generate_char_voice_id()
        try:
            registered = await tts_provider.register_voice(
                name=payload.name,
                ref_audio_wav=wav,
                ref_text=ref_text,
                description=description,
                metadata={
                    "voice_id": char_voice_id,
                    "voice_type": "personal",
                    "preview_id": generated_id,
                },
            )
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except Exception as exc:
            raise _bad_gateway("voice registration", exc) from exc

        upstream_id = str(
            (registered or {}).get("voice_id") or (registered or {}).get("id") or ""
        ).strip()
        if upstream_id and voice_store.is_safe_voice_id(upstream_id):
            char_voice_id = upstream_id

        voice_store.save_voice_metadata(
            voice_id=char_voice_id,
            name=payload.name,
            description=description,
            voice_type="personal",
            preview_id=generated_id,
            sample_text=ref_text,
        )
        return {
            "voice_id": char_voice_id,
            "name": payload.name,
            "description": description,
        }

    @app.post("/api/studio/voices/bake")
    async def bake_voice(payload: VoiceBakeRequest) -> dict[str, Any]:
        try:
            raw = await tts_provider.synthesize_design_pcm(
                text=payload.sample_text,
                voice_description=payload.description,
                cfg_scale=payload.cfg_scale,
                seed=payload.seed,
            )
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except Exception as exc:
            raise _bad_gateway("voice baking", exc) from exc

        pcm, rate = strip_wav_header_if_needed(raw, SAMPLE_RATE)
        wav = pcm_to_wav_bytes(pcm, rate)
        preview_id = voice_store.create_preview(
            wav,
            transcript=payload.sample_text,
            metadata={
                "voice_description": payload.description,
                "gender": payload.gender,
                "age": payload.age,
                "cfg_scale": payload.cfg_scale,
                "seed": payload.seed,
            },
        )
        result: dict[str, Any] = {
            "voice_id": payload.voice_id.strip(),
            "name": payload.name,
            "description": payload.description,
            "saved": False,
            "preview_id": preview_id,
            "sample_rate": rate,
            "audio_base64": base64.b64encode(wav).decode("ascii"),
        }
        if not payload.save:
            return result

        requested_id = payload.voice_id.strip()
        voice_id = (
            requested_id
            if voice_store.is_safe_voice_id(requested_id)
            else voice_store.generate_char_voice_id()
        )
        try:
            registered = await tts_provider.register_voice(
                name=payload.name,
                ref_audio_wav=wav,
                ref_text=payload.sample_text,
                description=payload.description,
                metadata={
                    "voice_id": voice_id,
                    "voice_type": "personal",
                    "gender": payload.gender,
                    "age": payload.age,
                    "cfg_scale": str(payload.cfg_scale),
                    "seed": str(payload.seed),
                    "preview_id": preview_id,
                },
            )
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except Exception as exc:
            raise _bad_gateway("voice registration", exc) from exc

        upstream_id = str(
            (registered or {}).get("voice_id") or (registered or {}).get("id") or ""
        ).strip()
        if upstream_id and voice_store.is_safe_voice_id(upstream_id):
            voice_id = upstream_id

        voice_store.save_voice_metadata(
            voice_id=voice_id,
            name=payload.name,
            description=payload.description,
            voice_type="personal",
            gender=payload.gender,
            age=payload.age,
            preview_id=preview_id,
            sample_text=payload.sample_text,
            tags=payload.tags,
            is_narrator=payload.is_narrator,
        )
        result.update({"voice_id": voice_id, "saved": True})
        return result

    # -- Stage 2: offline pack pipeline ---------------------------------
    @app.post("/api/studio/jobs", response_model=JobSubmitResponse)
    async def submit_studio_job(payload: StudioJobSubmitRequest) -> JobSubmitResponse:
        book_url = (payload.bookUrl or "").strip()
        if not book_url:
            raise HTTPException(status_code=400, detail="bookUrl is required")
        if not payload.chapters:
            raise HTTPException(status_code=400, detail="chapters must not be empty")
        try:
            if (payload.bookHash or "").strip():
                book_hash = pack_store.validate_book_hash(payload.bookHash)
            else:
                book_hash = hashlib.md5(book_url.encode("utf-8")).hexdigest()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if payload.cast:
            cast_store.merge_cast(
                book_hash,
                payload.cast,
                valid_voice_ids=_valid_voice_ids(),
            )
        if payload.pronunciationMap:
            cast_store.save_pronunciation(book_hash, payload.pronunciationMap)

        job_id = (payload.jobId or "").strip() or (
            f"job_{int(time.time())}_{secrets.token_hex(3)}"
        )
        entries: list[dict[str, Any]] = []
        for index, chapter in enumerate(payload.chapters):
            title = (chapter.chapterTitle or "").strip()
            paragraphs = list(chapter.paragraphs or [])
            digest = (chapter.contentDigest or "").strip().lower()
            includes_title = chapter.includesTitle
            if not digest:
                digest, computed = compute_content_digest(paragraphs, title)
                if includes_title is None:
                    includes_title = computed
            elif includes_title is None:
                _, includes_title = compute_content_digest(paragraphs, title)
            try:
                digest = pack_store.validate_content_digest(digest)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            chapter_index = int(chapter.chapterIndex) if chapter.chapterIndex else index
            pack_store.save_source(
                book_hash,
                digest,
                {
                    "schemaVersion": 2,
                    "bookUrl": book_url,
                    "bookTitle": payload.bookTitle,
                    "bookHash": book_hash,
                    "chapterUrl": chapter.chapterUrl,
                    "chapterIndex": chapter_index,
                    "chapterTitle": title,
                    "contentDigest": digest,
                    "includesTitle": bool(includes_title),
                    "paragraphs": paragraphs,
                    "stylePreset": payload.stylePreset,
                    "dramaMode": payload.dramaMode,
                    "narratorVoiceId": payload.narratorVoiceId,
                    "narratorVoiceName": payload.narratorVoiceName,
                    "pronunciationMap": payload.pronunciationMap,
                    "defaultVoices": payload.defaultVoices,
                    "cast": [entry.model_dump() for entry in payload.cast],
                },
            )
            entries.append(
                {
                    "contentDigest": digest,
                    "chapterIndex": chapter_index,
                    "chapterUrl": chapter.chapterUrl,
                    "chapterTitle": title,
                }
            )

        enqueued = pack_store.upsert_job_and_chapters(
            job_id,
            book_hash,
            book_url,
            entries,
            payload.bookTitle,
        )
        studio_worker.notify()
        return JobSubmitResponse(
            jobId=job_id,
            bookHash=book_hash,
            bookUrl=book_url,
            enqueued=enqueued,
            total=len(entries),
            status="queued",
        )

    # -- Stage 3: dashboard, queue controls, cast and segment regen -------
    @app.get("/api/studio/books")
    async def list_books() -> dict[str, list[BookSummaryItem]]:
        return {
            "books": [
                BookSummaryItem.model_validate(row)
                for row in pack_store.list_books()
            ]
        }

    @app.post("/api/studio/queue/pause")
    async def pause_queue() -> dict[str, bool]:
        studio_worker.pause()
        return {"paused": studio_worker.is_paused}

    @app.post("/api/studio/queue/resume")
    async def resume_queue() -> dict[str, bool]:
        studio_worker.resume()
        return {"paused": studio_worker.is_paused}

    @app.post("/api/studio/books/{book_hash}/chapters/{content_digest}/retry")
    async def retry_chapter(book_hash: str, content_digest: str) -> dict[str, Any]:
        try:
            requeued = pack_store.requeue_chapter(book_hash, content_digest)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not requeued:
            raise HTTPException(status_code=404, detail="Chapter not found")
        studio_worker.notify()
        return {
            "bookHash": book_hash.strip().lower(),
            "contentDigest": content_digest.strip().lower(),
            "requeued": True,
            "status": "pending",
        }

    @app.post(
        "/api/studio/packs/{book_hash}/{content_digest}"
        "/segments/{segment_id}/regen",
        response_model=SegmentRegenResponse,
    )
    async def regenerate_segment(
        book_hash: str,
        content_digest: str,
        segment_id: str,
        payload: SegmentRegenRequest,
    ) -> SegmentRegenResponse:
        try:
            result = await studio_worker.regenerate_segment(
                book_hash,
                content_digest,
                segment_id,
                speaker=payload.speaker,
                voice_id=payload.voiceId,
                emotion=payload.emotion,
                vocal_tag=payload.vocalTag,
                tts_text=payload.ttsText,
                seed=payload.seed,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail=str(exc) or "Pack not found"
            ) from exc
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"Segment not found: {exc}"
            ) from exc
        return SegmentRegenResponse.model_validate(result)

    @app.get(
        "/api/studio/books/{book_hash}/cast",
        response_model=BookCastPayload,
    )
    async def get_book_cast(book_hash: str) -> BookCastPayload:
        try:
            return _book_cast_payload(book_hash)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put(
        "/api/studio/books/{book_hash}/cast",
        response_model=BookCastPayload,
    )
    async def put_book_cast(
        book_hash: str, payload: BookCastPayload
    ) -> BookCastPayload:
        try:
            merged = cast_store.merge_cast(
                book_hash,
                payload.cast,
                valid_voice_ids=_valid_voice_ids(),
            )
            if payload.pronunciationMap:
                cast_store.save_pronunciation(
                    book_hash, payload.pronunciationMap
                )
            pack_store.invalidate_pending_plans(book_hash)
            return _book_cast_payload(
                book_hash, merged, fallback_book_url=payload.bookUrl
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/studio/books/{book_hash}/cast/merge-alias",
        response_model=BookCastPayload,
    )
    async def merge_cast_alias(
        book_hash: str, payload: CastAliasMergeRequest
    ) -> BookCastPayload:
        try:
            merged = cast_store.merge_alias(
                book_hash, payload.primaryName, payload.aliasName
            )
            pack_store.invalidate_pending_plans(book_hash)
            return _book_cast_payload(book_hash, merged)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/studio/books/{book_hash}/cast/reset-unlocked",
        response_model=BookCastPayload,
    )
    async def reset_unlocked_cast(book_hash: str) -> BookCastPayload:
        try:
            updated = cast_store.reset_unlocked_voices(book_hash)
            pack_store.invalidate_pending_plans(book_hash)
            return _book_cast_payload(book_hash, updated)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get(
        "/api/studio/books/{book_hash}/chapters",
        response_model=BookChaptersStatusResponse,
    )
    async def book_chapters(book_hash: str) -> BookChaptersStatusResponse:
        try:
            rows = pack_store.get_book_chapters(book_hash)
            book = pack_store.get_book(book_hash) or {}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        chapters = [_chapter_item(row) for row in rows]
        return BookChaptersStatusResponse(
            bookHash=book_hash.strip().lower(),
            bookUrl=str(book.get("book_url") or ""),
            total=len(chapters),
            ready=sum(1 for item in chapters if item.status == "ready"),
            chapters=chapters,
        )

    @app.get("/api/studio/packs/{book_hash}/{content_digest}.zip")
    async def download_pack(
        book_hash: str, content_digest: str, request: Request
    ) -> Response:
        try:
            manifest = pack_store.load_manifest(book_hash, content_digest)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if manifest is None:
            raise HTTPException(status_code=404, detail="Pack not found")
        version = int(manifest.get("packVersion") or 0)
        etag = f'"{version}"'
        if _etag_matches(request.headers.get("if-none-match", ""), etag):
            return Response(status_code=304, headers={"ETag": etag})
        try:
            data, built_version = await asyncio.to_thread(
                pack_store.build_pack_zip, book_hash, content_digest
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Pack not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=data,
            media_type="application/zip",
            headers={
                "ETag": f'"{built_version}"',
                "Content-Disposition": (
                    f'attachment; filename="{book_hash}-{content_digest}.zip"'
                ),
            },
        )

    @app.get("/api/studio/packs/{book_hash}/{content_digest}/manifest")
    async def pack_manifest(book_hash: str, content_digest: str) -> JSONResponse:
        try:
            manifest = pack_store.load_manifest(book_hash, content_digest)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if manifest is None:
            raise HTTPException(status_code=404, detail="Manifest not found")
        return JSONResponse(
            content=manifest,
            headers={"ETag": f'"{int(manifest.get("packVersion") or 0)}"'},
        )

    @app.get(
        "/api/studio/packs/{book_hash}/{content_digest}/segments/{segment_id}.opus"
    )
    async def pack_segment(
        book_hash: str, content_digest: str, segment_id: str
    ) -> Response:
        try:
            path = pack_store.segment_path(book_hash, content_digest, segment_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Segment not found")
        return Response(
            content=path.read_bytes(),
            media_type="audio/ogg",
            headers={
                "Cache-Control": "public, max-age=86400",
                "ETag": f'"{segment_id}"',
            },
        )

    @app.get("/api/studio/silence/{duration_ms}.opus")
    async def silence_opus(duration_ms: int) -> Response:
        clamped = max(40, min(2000, int(duration_ms)))
        audio = silence_cache.get(clamped)
        if audio is None:
            try:
                audio = await asyncio.to_thread(
                    generate_silence_opus,
                    clamped,
                    "24k",
                    studio_config.ffmpeg_bin,
                )
            except Exception as exc:
                logger.exception("Silence generation failed")
                raise HTTPException(
                    status_code=500,
                    detail=f"Silence generation failed: {exc}",
                ) from exc
            silence_cache[clamped] = audio
        return Response(
            content=audio,
            media_type="audio/ogg",
            headers={
                "Cache-Control": "public, max-age=86400",
                "ETag": f'"silence-{clamped}"',
            },
        )

    return app


app = create_app()


def main() -> None:
    """Run the service with the configured host/port."""
    import uvicorn

    cfg = load_config()
    uvicorn.run("app.main:app", host=cfg.host, port=cfg.port, reload=False)


if __name__ == "__main__":
    main()


__all__ = ["app", "create_app", "main"]
