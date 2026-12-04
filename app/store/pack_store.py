"""SQLite + filesystem pack store for the Stage 2 offline studio pipeline.

Layout::

    <data_dir>/studio.db                       (SQLite, WAL mode)
    <data_dir>/packs/{bookHash}/{digest}/      (source/plan/manifest/segments)

Every hash and segment id is validated with a strict regex before it is used
as a path component, so a malicious job payload can never escape ``packs``.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Mapping, Sequence

DB_FILENAME = "studio.db"
PACKS_DIRNAME = "packs"
MANIFEST_FILENAME = "manifest.json"
SOURCE_FILENAME = "source.json"
PLAN_FILENAME = "plan.json"
SEGMENT_RESULTS_FILENAME = "segment_results.json"

HASH_RE = re.compile(r"^[0-9a-f]{8,64}$")
SEGMENT_ID_RE = re.compile(r"^seg_[0-9]{1,4}$")
TAKE_ID_RE = re.compile(r"^take_[0-9]{3,6}$")
TAKES_DIRNAME = ".takes"

STATUSES: tuple[str, ...] = (
    "pending",
    "directing",
    "synthesizing",
    "ready",
    "failed",
)

ACTIVE_STATUSES = frozenset({"directing", "synthesizing"})


class ActiveChapterError(RuntimeError):
    """Raised when a deletion would race an actively processing chapter."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    book_hash      TEXT PRIMARY KEY,
    book_url       TEXT NOT NULL DEFAULT '',
    book_title     TEXT NOT NULL DEFAULT '',
    total_chapters INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL DEFAULT 0,
    updated_at     REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS chapters (
    book_hash          TEXT NOT NULL,
    content_digest     TEXT NOT NULL,
    chapter_index      INTEGER NOT NULL DEFAULT 0,
    chapter_url        TEXT NOT NULL DEFAULT '',
    chapter_title      TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'pending',
    progress           REAL NOT NULL DEFAULT 0,
    total_segments     INTEGER NOT NULL DEFAULT 0,
    completed_segments INTEGER NOT NULL DEFAULT 0,
    pack_version       INTEGER NOT NULL DEFAULT 0,
    warn_count         INTEGER NOT NULL DEFAULT 0,
    error_message      TEXT NOT NULL DEFAULT '',
    updated_at         REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (book_hash, content_digest)
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id             TEXT PRIMARY KEY,
    book_hash          TEXT NOT NULL,
    book_url           TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'queued',
    total_chapters     INTEGER NOT NULL DEFAULT 0,
    completed_chapters INTEGER NOT NULL DEFAULT 0,
    error_message      TEXT NOT NULL DEFAULT '',
    created_at         REAL NOT NULL DEFAULT 0,
    updated_at         REAL NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_chapters_status
    ON chapters (status, chapter_index);
"""


class PackStore:
    """Persistent chapter queue plus immutable per-digest audio packs."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.db_path = self.data_dir / DB_FILENAME
        self.packs_dir = self.data_dir / PACKS_DIRNAME
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.packs_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    # -- validation -----------------------------------------------------
    @staticmethod
    def validate_book_hash(book_hash: str) -> str:
        value = str(book_hash or "").strip().lower()
        if not HASH_RE.fullmatch(value):
            raise ValueError(f"Invalid book_hash: {book_hash!r}")
        return value

    @staticmethod
    def validate_content_digest(content_digest: str) -> str:
        value = str(content_digest or "").strip().lower()
        if not HASH_RE.fullmatch(value):
            raise ValueError(f"Invalid content_digest: {content_digest!r}")
        return value

    @staticmethod
    def validate_segment_id(segment_id: str) -> str:
        value = str(segment_id or "").strip()
        if not SEGMENT_ID_RE.fullmatch(value):
            raise ValueError(f"Invalid segment_id: {segment_id!r}")
        return value

    @staticmethod
    def validate_take_id(take_id: str) -> str:
        value = str(take_id or "").strip()
        if not TAKE_ID_RE.fullmatch(value):
            raise ValueError(f"Invalid take_id: {take_id!r}")
        return value

    # -- paths ----------------------------------------------------------
    def pack_dir(self, book_hash: str, content_digest: str) -> Path:
        directory = (
            self.packs_dir
            / self.validate_book_hash(book_hash)
            / self.validate_content_digest(content_digest)
        )
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def source_path(self, book_hash: str, content_digest: str) -> Path:
        return self.pack_dir(book_hash, content_digest) / SOURCE_FILENAME

    def plan_path(self, book_hash: str, content_digest: str) -> Path:
        return self.pack_dir(book_hash, content_digest) / PLAN_FILENAME

    def manifest_path(self, book_hash: str, content_digest: str) -> Path:
        return self.pack_dir(book_hash, content_digest) / MANIFEST_FILENAME

    def segment_results_path(self, book_hash: str, content_digest: str) -> Path:
        return self.pack_dir(book_hash, content_digest) / SEGMENT_RESULTS_FILENAME

    def segment_path(
        self, book_hash: str, content_digest: str, segment_id: str
    ) -> Path:
        return (
            self.pack_dir(book_hash, content_digest)
            / f"{self.validate_segment_id(segment_id)}.opus"
        )

    # -- per-segment take history ---------------------------------------
    def takes_dir(
        self, book_hash: str, content_digest: str, segment_id: str
    ) -> Path:
        directory = (
            self.pack_dir(book_hash, content_digest)
            / TAKES_DIRNAME
            / self.validate_segment_id(segment_id)
        )
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _takes_json_path(
        self, book_hash: str, content_digest: str, segment_id: str
    ) -> Path:
        return self.takes_dir(book_hash, content_digest, segment_id) / "takes.json"

    @staticmethod
    def _take_record(take_id: str, meta: dict[str, Any] | None) -> dict[str, Any]:
        source = dict(meta) if isinstance(meta, dict) else {}
        cfg_scale = source.get("cfgScale")
        try:
            cfg_value = float(cfg_scale) if cfg_scale is not None else None
        except (TypeError, ValueError):
            cfg_value = None
        record = dict(source)
        record.update(
            {
                "takeId": take_id,
                "audioFile": f"{take_id}.opus",
                "durationMs": int(source.get("durationMs") or 0),
                "qualityFlag": str(source.get("qualityFlag") or "ok"),
                "qualityNote": str(source.get("qualityNote") or ""),
                "seed": int(source.get("seed") or 42),
                "cfgScale": cfg_value,
                "pauseAfterMs": int(source.get("pauseAfterMs") or 0),
                "createdAt": float(source.get("createdAt") or time.time()),
            }
        )
        return record

    def load_takes(
        self, book_hash: str, content_digest: str, segment_id: str
    ) -> dict[str, Any]:
        segment_id = self.validate_segment_id(segment_id)
        payload = self._read_json(
            self._takes_json_path(book_hash, content_digest, segment_id)
        )
        if not isinstance(payload, dict):
            return {"segmentId": segment_id, "activeTakeId": "", "takes": []}
        takes = payload.get("takes")
        return {
            "segmentId": segment_id,
            "activeTakeId": str(payload.get("activeTakeId") or ""),
            "takes": [dict(item) for item in takes if isinstance(item, dict)]
            if isinstance(takes, list)
            else [],
        }

    def archive_existing_take_if_needed(
        self,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        existing_meta: dict[str, Any],
    ) -> None:
        """Preserve the current audio as ``take_001`` exactly once."""
        segment_id = self.validate_segment_id(segment_id)
        takes_json = self._takes_json_path(
            book_hash, content_digest, segment_id
        )
        if takes_json.is_file():
            return
        segment_file = self.segment_path(book_hash, content_digest, segment_id)
        if not segment_file.is_file():
            return
        data = segment_file.read_bytes()
        take_path = self.takes_dir(
            book_hash, content_digest, segment_id
        ) / "take_001.opus"
        self._atomic_write_bytes(take_path, data)
        record = self._take_record("take_001", existing_meta)
        self._atomic_write_json(
            takes_json,
            {
                "segmentId": segment_id,
                "activeTakeId": "take_001",
                "takes": [record],
            },
        )

    def record_new_take(
        self,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        opus_bytes: bytes,
        meta: dict[str, Any],
        *,
        max_takes: int = 5,
    ) -> dict[str, Any]:
        """Append a freshly synthesised take and prune old inactive ones."""
        segment_id = self.validate_segment_id(segment_id)
        payload = self.load_takes(book_hash, content_digest, segment_id)
        takes: list[dict[str, Any]] = payload["takes"]
        highest = 0
        for item in takes:
            match = TAKE_ID_RE.fullmatch(str(item.get("takeId") or ""))
            if match:
                highest = max(highest, int(str(item["takeId"])[5:]))
        take_id = f"take_{highest + 1:03d}"
        take_path = self.takes_dir(
            book_hash, content_digest, segment_id
        ) / f"{take_id}.opus"
        self._atomic_write_bytes(take_path, bytes(opus_bytes))
        record = self._take_record(take_id, meta)
        takes.append(record)
        active_id = take_id
        keep = max(int(max_takes), 1)
        while len(takes) > keep:
            victim = next(
                (
                    item
                    for item in takes
                    if str(item.get("takeId") or "") != active_id
                ),
                None,
            )
            if victim is None:
                break
            takes.remove(victim)
            victim_path = (
                self.takes_dir(book_hash, content_digest, segment_id)
                / f"{str(victim.get('takeId') or '')}.opus"
            )
            with contextlib.suppress(OSError):
                victim_path.unlink()
        payload = {
            "segmentId": segment_id,
            "activeTakeId": active_id,
            "takes": takes,
        }
        self._atomic_write_json(
            self._takes_json_path(book_hash, content_digest, segment_id), payload
        )
        return payload

    def activate_take(
        self,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        take_id: str,
    ) -> dict[str, Any]:
        """Restore ``take_NNN.opus`` over the live segment audio."""
        segment_id = self.validate_segment_id(segment_id)
        take_id = self.validate_take_id(take_id)
        payload = self.load_takes(book_hash, content_digest, segment_id)
        target = next(
            (
                item
                for item in payload["takes"]
                if str(item.get("takeId") or "") == take_id
            ),
            None,
        )
        if target is None:
            raise KeyError(take_id)
        data = self.read_take_bytes(
            book_hash, content_digest, segment_id, take_id
        )
        self.write_segment(book_hash, content_digest, segment_id, data)
        payload["activeTakeId"] = take_id
        self._atomic_write_json(
            self._takes_json_path(book_hash, content_digest, segment_id), payload
        )
        return dict(target)

    def read_take_bytes(
        self,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        take_id: str,
    ) -> bytes:
        segment_id = self.validate_segment_id(segment_id)
        take_id = self.validate_take_id(take_id)
        path = (
            self.takes_dir(book_hash, content_digest, segment_id)
            / f"{take_id}.opus"
        )
        if not path.is_file():
            raise FileNotFoundError(f"Take not found: {take_id}")
        return path.read_bytes()

    # -- sqlite helpers -------------------------------------------------
    def _init_db(self) -> None:
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)

    @contextlib.contextmanager
    def _connection(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    # -- JSON / bytes helpers -------------------------------------------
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

    @staticmethod
    def _read_json(path: Path) -> Any:
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    # -- source / plan / results ----------------------------------------
    def save_source(
        self, book_hash: str, content_digest: str, payload: Mapping[str, Any]
    ) -> Path:
        path = self.source_path(book_hash, content_digest)
        self._atomic_write_json(path, dict(payload))
        return path

    def load_source(self, book_hash: str, content_digest: str) -> dict[str, Any] | None:
        payload = self._read_json(self.source_path(book_hash, content_digest))
        return payload if isinstance(payload, dict) else None

    def save_plan(
        self, book_hash: str, content_digest: str, plan: Mapping[str, Any]
    ) -> Path:
        path = self.plan_path(book_hash, content_digest)
        self._atomic_write_json(path, dict(plan))
        return path

    def load_plan(self, book_hash: str, content_digest: str) -> dict[str, Any] | None:
        payload = self._read_json(self.plan_path(book_hash, content_digest))
        return payload if isinstance(payload, dict) else None

    def save_segment_results(
        self,
        book_hash: str,
        content_digest: str,
        results: Mapping[str, Any],
    ) -> Path:
        path = self.segment_results_path(book_hash, content_digest)
        self._atomic_write_json(path, dict(results))
        return path

    def load_segment_results(
        self, book_hash: str, content_digest: str
    ) -> dict[str, Any]:
        payload = self._read_json(self.segment_results_path(book_hash, content_digest))
        if isinstance(payload, dict):
            nested = payload.get("segments")
            if isinstance(nested, list):
                return {
                    str(item.get("segmentId") or item.get("segment_id")): item
                    for item in nested
                    if isinstance(item, dict)
                    and (item.get("segmentId") or item.get("segment_id"))
                }
            return payload
        if isinstance(payload, list):
            return {
                str(item.get("segmentId") or item.get("segment_id")): item
                for item in payload
                if isinstance(item, dict)
                and (item.get("segmentId") or item.get("segment_id"))
            }
        return {}

    def write_segment(
        self,
        book_hash: str,
        content_digest: str,
        segment_id: str,
        data: bytes,
    ) -> Path:
        path = self.segment_path(book_hash, content_digest, segment_id)
        self._atomic_write_bytes(path, data)
        return path

    def save_manifest_atomic(
        self,
        book_hash: str,
        content_digest: str,
        manifest: Mapping[str, Any] | Any,
    ) -> dict[str, Any]:
        if hasattr(manifest, "model_dump"):
            payload = manifest.model_dump()
        else:
            payload = dict(manifest)
        self._atomic_write_json(self.manifest_path(book_hash, content_digest), payload)
        return payload

    def load_manifest(
        self, book_hash: str, content_digest: str
    ) -> dict[str, Any] | None:
        payload = self._read_json(self.manifest_path(book_hash, content_digest))
        return payload if isinstance(payload, dict) else None

    # -- books / chapters / jobs ---------------------------------------
    def get_book(self, book_hash: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM books WHERE book_hash = ?",
                (self.validate_book_hash(book_hash),),
            ).fetchone()
        return dict(row) if row is not None else None

    def upsert_job_and_chapters(
        self,
        job_id: str,
        book_hash: str,
        book_url: str = "",
        chapters: Sequence[Mapping[str, Any]] | None = None,
        book_title: str = "",
    ) -> int:
        """Persist a job and its chapters; return how many still need work."""
        book_hash = self.validate_book_hash(book_hash)
        entries = list(chapters or [])
        now = time.time()
        enqueued = 0
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO books(book_hash, book_url, book_title, total_chapters,"
                " created_at, updated_at) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(book_hash) DO UPDATE SET"
                " book_url=excluded.book_url, book_title=excluded.book_title,"
                " total_chapters=excluded.total_chapters, updated_at=excluded.updated_at",
                (book_hash, book_url, book_title, len(entries), now, now),
            )
            conn.execute(
                "INSERT INTO jobs(job_id, book_hash, book_url, status, total_chapters,"
                " completed_chapters, error_message, created_at, updated_at)"
                " VALUES(?,?,?,'queued',?,0,'',?,?)"
                " ON CONFLICT(job_id) DO UPDATE SET book_hash=excluded.book_hash,"
                " book_url=excluded.book_url, total_chapters=excluded.total_chapters,"
                " updated_at=excluded.updated_at",
                (job_id, book_hash, book_url, len(entries), now, now),
            )
            for index, chapter in enumerate(entries):
                digest = self.validate_content_digest(
                    str(
                        chapter.get("contentDigest")
                        or chapter.get("content_digest")
                        or ""
                    )
                )
                existing = conn.execute(
                    "SELECT status FROM chapters WHERE book_hash=? AND"
                    " content_digest=?",
                    (book_hash, digest),
                ).fetchone()
                if existing is None or existing["status"] != "ready":
                    enqueued += 1
                chapter_index = chapter.get("chapterIndex")
                if chapter_index is None:
                    chapter_index = chapter.get("chapter_index")
                if chapter_index is None:
                    chapter_index = index
                chapter_index = int(chapter_index)
                conn.execute(
                    "INSERT INTO chapters(book_hash, content_digest, chapter_index,"
                    " chapter_url, chapter_title, status, progress, total_segments,"
                    " completed_segments, pack_version, warn_count, error_message,"
                    " updated_at) VALUES(?,?,?,?,?,'pending',0,0,0,0,0,'',?)"
                    " ON CONFLICT(book_hash, content_digest) DO UPDATE SET"
                    " chapter_index=excluded.chapter_index,"
                    " chapter_url=excluded.chapter_url,"
                    " chapter_title=excluded.chapter_title,"
                    " status=CASE WHEN chapters.status = 'failed' THEN 'pending'"
                    " ELSE chapters.status END,"
                    " error_message=CASE WHEN chapters.status = 'failed' THEN ''"
                    " ELSE chapters.error_message END,"
                    " updated_at=excluded.updated_at",
                    (
                        book_hash,
                        digest,
                        chapter_index,
                        str(chapter.get("chapterUrl") or ""),
                        str(chapter.get("chapterTitle") or ""),
                        now,
                    ),
                )
        return enqueued

    def list_books(self) -> list[dict[str, Any]]:
        """Aggregate every book with its chapter counters for the dashboard."""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT b.book_hash, b.book_url, b.book_title, b.updated_at,"
                " COUNT(c.content_digest) AS total,"
                " COALESCE(SUM(CASE WHEN c.status = 'ready' THEN 1 ELSE 0 END), 0)"
                " AS ready,"
                " COALESCE(SUM(CASE WHEN c.status IN"
                " ('pending','directing','synthesizing') THEN 1 ELSE 0 END), 0)"
                " AS pending,"
                " COALESCE(SUM(CASE WHEN c.status = 'failed' THEN 1 ELSE 0 END), 0)"
                " AS failed,"
                " COALESCE(SUM(c.warn_count), 0) AS warn_count"
                " FROM books b LEFT JOIN chapters c ON c.book_hash = b.book_hash"
                " GROUP BY b.book_hash, b.book_url, b.book_title, b.updated_at"
                " ORDER BY b.updated_at DESC, b.book_hash ASC"
            ).fetchall()
        return [
            {
                "bookHash": str(row["book_hash"]),
                "bookUrl": str(row["book_url"] or ""),
                "bookTitle": str(row["book_title"] or ""),
                "total": int(row["total"] or 0),
                "ready": int(row["ready"] or 0),
                "pending": int(row["pending"] or 0),
                "failed": int(row["failed"] or 0),
                "warnCount": int(row["warn_count"] or 0),
                "updatedAt": float(row["updated_at"] or 0.0),
            }
            for row in rows
        ]

    def requeue_chapter(self, book_hash: str, content_digest: str) -> bool:
        """Reset an existing chapter to ``pending`` for a manual retry."""
        book_hash = self.validate_book_hash(book_hash)
        content_digest = self.validate_content_digest(content_digest)
        with self._connection() as conn:
            cursor = conn.execute(
                "UPDATE chapters SET status='pending', error_message='', updated_at=?"
                " WHERE book_hash=? AND content_digest=?",
                (time.time(), book_hash, content_digest),
            )
        return cursor.rowcount > 0

    def list_unfinished_chapters(self) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM chapters WHERE status IN"
                " ('pending','directing','synthesizing')"
                " ORDER BY chapter_index ASC, updated_at ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_next_pending_chapter(self) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM chapters WHERE status = 'pending'"
                " ORDER BY chapter_index ASC, updated_at ASC LIMIT 1"
            ).fetchone()
        return dict(row) if row is not None else None

    def get_upcoming_pending_chapters(
        self,
        *,
        book_hash: str | None = None,
        exclude_digests: set[str] | None = None,
        limit: int = 2,
    ) -> list[dict[str, Any]]:
        """Return the next pending chapters in queue order for prefetching."""
        if limit <= 0:
            return []
        excluded = {
            str(digest).strip().lower() for digest in (exclude_digests or set())
        }
        if book_hash:
            sql = (
                "SELECT * FROM chapters WHERE status = 'pending'"
                " AND book_hash = ?"
                " ORDER BY chapter_index ASC, updated_at ASC"
            )
            params: tuple[Any, ...] = (self.validate_book_hash(book_hash),)
        else:
            sql = (
                "SELECT * FROM chapters WHERE status = 'pending'"
                " ORDER BY chapter_index ASC, updated_at ASC"
            )
            params = ()
        with self._connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        matched = [
            row
            for row in rows
            if str(row["content_digest"]).strip().lower() not in excluded
        ]
        return [dict(row) for row in matched[:limit]]

    def invalidate_pending_plans(self, book_hash: str) -> int:
        """Delete cached plans for pending chapters; return how many were removed."""
        book_hash = self.validate_book_hash(book_hash)
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT content_digest FROM chapters WHERE book_hash = ?"
                " AND status = 'pending'",
                (book_hash,),
            ).fetchall()
        removed = 0
        for row in rows:
            path = self.plan_path(book_hash, str(row["content_digest"]))
            if path.is_file():
                path.unlink()
                removed += 1
        return removed

    def update_chapter_progress(
        self,
        book_hash: str,
        content_digest: str,
        *,
        status: str | None = None,
        progress: float | None = None,
        total_segments: int | None = None,
        completed_segments: int | None = None,
        pack_version: int | None = None,
        warn_count: int | None = None,
        error_message: str | None = None,
    ) -> None:
        assignments: list[str] = []
        values: list[Any] = []
        for column, value in (
            ("status", status),
            ("progress", progress),
            ("total_segments", total_segments),
            ("completed_segments", completed_segments),
            ("pack_version", pack_version),
            ("warn_count", warn_count),
            ("error_message", error_message),
        ):
            if value is None:
                continue
            assignments.append(f"{column} = ?")
            values.append(value)
        if not assignments:
            return
        assignments.append("updated_at = ?")
        values.append(time.time())
        values.extend(
            [
                self.validate_book_hash(book_hash),
                self.validate_content_digest(content_digest),
            ]
        )
        with self._connection() as conn:
            conn.execute(
                "UPDATE chapters SET " + ", ".join(assignments)
                + " WHERE book_hash = ? AND content_digest = ?",
                values,
            )

    def mark_chapter_ready(
        self,
        book_hash: str,
        content_digest: str,
        pack_version: int,
        warn_count: int = 0,
    ) -> None:
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                "UPDATE chapters SET status='ready', progress=1.0,"
                " pack_version=?, warn_count=?, error_message='',"
                " completed_segments=total_segments, updated_at=?"
                " WHERE book_hash=? AND content_digest=?",
                (
                    int(pack_version),
                    int(warn_count),
                    now,
                    self.validate_book_hash(book_hash),
                    self.validate_content_digest(content_digest),
                ),
            )

    def mark_chapter_failed(
        self, book_hash: str, content_digest: str, error_message: str
    ) -> None:
        self.update_chapter_progress(
            book_hash,
            content_digest,
            status="failed",
            error_message=str(error_message or "")[:2000],
        )

    def get_book_chapters(self, book_hash: str) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM chapters WHERE book_hash=?"
                " ORDER BY chapter_index ASC, updated_at ASC",
                (self.validate_book_hash(book_hash),),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_chapter_status(
        self, book_hash: str, content_digest: str
    ) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM chapters WHERE book_hash=? AND content_digest=?",
                (
                    self.validate_book_hash(book_hash),
                    self.validate_content_digest(content_digest),
                ),
            ).fetchone()
        return dict(row) if row is not None else None

    # -- pack archive ---------------------------------------------------
    def build_pack_zip(
        self, book_hash: str, content_digest: str
    ) -> tuple[bytes, int]:
        """Return ``(zip_bytes, pack_version)`` with manifest + every segment."""
        manifest_path = self.manifest_path(book_hash, content_digest)
        manifest = self.load_manifest(book_hash, content_digest)
        if manifest is None:
            raise FileNotFoundError("manifest.json is missing")
        version = int(manifest.get("packVersion") or 0)
        directory = self.pack_dir(book_hash, content_digest)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr("manifest.json", manifest_path.read_bytes())
            for path in sorted(directory.iterdir()):
                if (
                    path.is_file()
                    and path.suffix == ".opus"
                    and SEGMENT_ID_RE.fullmatch(path.stem)
                ):
                    archive.write(path, arcname=path.name)
        return buffer.getvalue(), version

    def queue_counts(self) -> dict[str, int]:
        counts = {status: 0 for status in STATUSES}
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS total FROM chapters GROUP BY status"
            ).fetchall()
        for row in rows:
            counts[str(row["status"])] = int(row["total"])
        counts["total"] = sum(value for key, value in counts.items() if key != "total")
        return counts

    # -- disk usage / deletion ------------------------------------------
    def book_disk_bytes(self, book_hash: str) -> int:
        book_hash = self.validate_book_hash(book_hash)
        directory = self.packs_dir / book_hash
        if not directory.is_dir():
            return 0
        total = 0
        for path in directory.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    continue
        return total

    def pack_disk_bytes(self, book_hash: str, content_digest: str) -> int:
        book_hash = self.validate_book_hash(book_hash)
        content_digest = self.validate_content_digest(content_digest)
        directory = self.packs_dir / book_hash / content_digest
        if not directory.is_dir():
            return 0
        total = 0
        for path in directory.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    continue
        return total

    def delete_pack(self, book_hash: str, content_digest: str) -> int:
        book_hash = self.validate_book_hash(book_hash)
        content_digest = self.validate_content_digest(content_digest)
        with self._connection() as conn:
            row = conn.execute(
                "SELECT status FROM chapters WHERE book_hash=? AND content_digest=?",
                (book_hash, content_digest),
            ).fetchone()
            if row is not None and str(row["status"]) in ACTIVE_STATUSES:
                raise ActiveChapterError(
                    "Chapter is currently active; pause queue first"
                )
            freed = self.pack_disk_bytes(book_hash, content_digest)
            shutil.rmtree(
                self.packs_dir / book_hash / content_digest, ignore_errors=True
            )
            conn.execute(
                "DELETE FROM chapters WHERE book_hash=? AND content_digest=?",
                (book_hash, content_digest),
            )
            remaining = conn.execute(
                "SELECT COUNT(*) FROM chapters WHERE book_hash=?", (book_hash,)
            ).fetchone()[0]
            conn.execute(
                "UPDATE books SET total_chapters=? WHERE book_hash=?",
                (int(remaining), book_hash),
            )
        return int(freed)

    def delete_book(self, book_hash: str) -> int:
        book_hash = self.validate_book_hash(book_hash)
        statuses = sorted(ACTIVE_STATUSES)
        placeholders = ", ".join("?" for _ in statuses)
        with self._connection() as conn:
            active = conn.execute(
                "SELECT 1 FROM chapters WHERE book_hash=? AND status IN ("
                + placeholders
                + ") LIMIT 1",
                (book_hash, *statuses),
            ).fetchone()
            if active is not None:
                raise ActiveChapterError(
                    "Book has active chapters; pause queue first"
                )
            freed = self.book_disk_bytes(book_hash)
            shutil.rmtree(self.packs_dir / book_hash, ignore_errors=True)
            conn.execute("DELETE FROM chapters WHERE book_hash=?", (book_hash,))
            conn.execute("DELETE FROM jobs WHERE book_hash=?", (book_hash,))
            conn.execute("DELETE FROM books WHERE book_hash=?", (book_hash,))
        return int(freed)


__all__ = [
    "ACTIVE_STATUSES",
    "ActiveChapterError",
    "DB_FILENAME",
    "HASH_RE",
    "MANIFEST_FILENAME",
    "PACKS_DIRNAME",
    "PLAN_FILENAME",
    "PackStore",
    "SEGMENT_ID_RE",
    "SEGMENT_RESULTS_FILENAME",
    "SOURCE_FILENAME",
    "STATUSES",
    "TAKE_ID_RE",
    "TAKES_DIRNAME",
]
