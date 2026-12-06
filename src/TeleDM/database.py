"""
database.py — Async-safe SQLite database layer for TeleDM.

Implements:
- a single long-lived SQLite connection
- WAL mode for concurrency
- asyncio.Lock for safe usage across coroutines
- aiosqlite for non-blocking database I/O
- automatic schema creation & indexing
- JSON encoding/decoding for metadata
"""

from __future__ import annotations

import json
import asyncio
import aiosqlite
import atexit
from dataclasses import dataclass
from typing import Optional, Dict, Any, List

from .utils import LogManager, get_database_path


# ---------------------------------------------------------------------------
# Dataclasses for typed row mapping
# ---------------------------------------------------------------------------

@dataclass
class DownloadRecord:
    id: int
    file_id: str
    file_name: str
    file_size: Optional[int]
    download_path: Optional[str]
    status: str
    progress: float
    downloaded_bytes: int
    error_message: Optional[str]
    retry_count: int
    created_at: Optional[str]
    started_at: Optional[str]
    completed_at: Optional[str]
    chat_id: Optional[str]
    message_id: Optional[int]
    metadata: Optional[Dict[str, Any]]


# ---------------------------------------------------------------------------
# Database Manager
# ---------------------------------------------------------------------------

class Database:
    """Async-safe SQLite database for storing download information."""

    def __init__(self, db_path: Optional[str] = None, *, register_cleanup: bool = True):
        self.db_path = db_path or get_database_path()
        self.logger = LogManager.get("Database")
        self._lock = asyncio.Lock()
        self._conn: Optional[aiosqlite.Connection] = None

        if register_cleanup:
            atexit.register(lambda: asyncio.run(self.close()))

    # ---------------------- LIFECYCLE ----------------------

    async def connect(self):
        """Open SQLite connection with async support and apply PRAGMAs."""
        if self._conn is not None:
            return

        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row

        # Apply optimal pragmas
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")

        await self._create_schema()
        await self._create_indexes()

        self.logger.info("Async SQLite connection established.")

    async def close(self):
        """Gracefully close database connection."""
        if self._conn:
            await self._conn.close()
            self._conn = None
            self.logger.info("Database connection closed.")

    # ---------------------- SCHEMA ----------------------

    async def _create_schema(self):
        """Create tables if not exists."""
        async with self._conn.execute("""
            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id TEXT UNIQUE NOT NULL,
                file_name TEXT NOT NULL,
                file_size INTEGER,
                download_path TEXT,
                status TEXT DEFAULT 'pending',
                progress REAL DEFAULT 0.0,
                downloaded_bytes INTEGER DEFAULT 0,
                error_message TEXT,
                retry_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                started_at TIMESTAMP,
                completed_at TIMESTAMP,
                chat_id TEXT,
                message_id INTEGER,
                metadata TEXT
            )
        """):
            pass

        async with self._conn.execute("""
            CREATE TABLE IF NOT EXISTS download_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT UNIQUE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                ended_at TIMESTAMP
            )
        """):
            pass

        async with self._conn.execute("""
            CREATE TABLE IF NOT EXISTS archive_test_results (
                archive_key TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                verdict TEXT NOT NULL,
                detail TEXT NOT NULL
            )
        """):
            pass

        await self._conn.commit()
        self.logger.info("Database schema created.")

    async def _create_indexes(self):
        """Create indexes for performance."""
        queries = [
            "CREATE INDEX IF NOT EXISTS idx_file_id ON downloads(file_id);",
            "CREATE INDEX IF NOT EXISTS idx_status ON downloads(status);",
            "CREATE INDEX IF NOT EXISTS idx_created_at ON downloads(created_at);",
        ]

        for q in queries:
            await self._conn.execute(q)

        await self._conn.commit()
        self.logger.info("Database indexes ensured.")

    # --------------------------------------------------------------------------
    # HELPERS
    # --------------------------------------------------------------------------

    def _row_to_record(self, row: aiosqlite.Row) -> DownloadRecord:
        md = row["metadata"]
        return DownloadRecord(
            id=row["id"],
            file_id=row["file_id"],
            file_name=row["file_name"],
            file_size=row["file_size"],
            download_path=row["download_path"],
            status=row["status"],
            progress=row["progress"],
            downloaded_bytes=row["downloaded_bytes"],
            error_message=row["error_message"],
            retry_count=row["retry_count"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            chat_id=row["chat_id"],
            message_id=row["message_id"],
            metadata=json.loads(md) if md else None,
        )

    # --------------------------------------------------------------------------
    # CRUD METHODS
    # --------------------------------------------------------------------------

    async def add_download(self, *, file_id: str, file_name: str,
                           file_size: Optional[int] = None,
                           download_path: Optional[str] = None,
                           chat_id: Optional[str] = None,
                           message_id: Optional[int] = None,
                           metadata: Optional[Dict] = None,
                           skip_existing: bool = False, held: bool = False) -> Optional[int]:
        """Insert a new download item."""
        async with self._lock:
            q = """
                INSERT OR IGNORE INTO downloads
                (file_id, file_name, file_size, download_path, chat_id, message_id, metadata, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """

            md = json.dumps(metadata) if metadata else None
            status = "held" if held else "pending"
            async with self._conn.execute(q, (file_id, file_name, file_size, download_path, chat_id, message_id, md, status)) as cursor:
                inserted = cursor.rowcount == 1
            await self._conn.commit()
            if skip_existing and not inserted:
                return None

            # Fetch row id
            async with self._conn.execute(
                "SELECT id FROM downloads WHERE file_id = ?", (file_id,)
            ) as cursor:
                row = await cursor.fetchone()
                self.logger.info(f"Added/exists: {file_name} → DB ID {row['id']}")
                return row["id"]

    async def release_held_download(self, file_id: str) -> Optional[DownloadRecord]:
        return await self.transition_download(file_id, ("held",), "pending")

    async def transition_download(self, file_id: str, current_statuses: tuple, status: str) -> Optional[DownloadRecord]:
        records = await self.transition_downloads((file_id,), current_statuses, status)
        return records[0] if records else None

    async def transition_downloads(self, file_ids, current_statuses: tuple, status: str) -> List[DownloadRecord]:
        placeholders = ", ".join("?" for _ in current_statuses)
        records = []
        async with self._lock:
            try:
                for file_id in dict.fromkeys(file_ids):
                    async with self._conn.execute(
                        f"UPDATE downloads SET status = ?, error_message = NULL WHERE file_id = ? AND status IN ({placeholders})",
                        (status, file_id, *current_statuses),
                    ) as cursor:
                        changed = cursor.rowcount == 1
                    if changed:
                        async with self._conn.execute("SELECT * FROM downloads WHERE file_id = ?", (file_id,)) as cursor:
                            records.append(self._row_to_record(await cursor.fetchone()))
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
        return records

    async def begin_download(self, record_id: int) -> Optional[DownloadRecord]:
        async with self._lock:
            async with self._conn.execute(
                "UPDATE downloads SET status = 'downloading', error_message = NULL, started_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND status = 'pending'", (record_id,)
            ) as cursor:
                started = cursor.rowcount == 1
            row = None
            if started:
                async with self._conn.execute("SELECT * FROM downloads WHERE id = ?", (record_id,)) as cursor:
                    row = await cursor.fetchone()
            await self._conn.commit()
            return self._row_to_record(row) if row else None

    async def get_archive_test_results(self, identities):
        results = {}
        async with self._lock:
            for index, (key, fingerprint) in identities.items():
                async with self._conn.execute(
                    "SELECT verdict, detail FROM archive_test_results WHERE archive_key = ? AND fingerprint = ?",
                    (key, fingerprint),
                ) as cursor:
                    row = await cursor.fetchone()
                if row is not None:
                    results[index] = (row["verdict"], row["detail"])
        return results

    async def save_archive_test_results(self, results):
        async with self._lock:
            try:
                async with self._conn.executemany(
                    """
                    INSERT INTO archive_test_results (archive_key, fingerprint, verdict, detail) VALUES (?, ?, ?, ?)
                    ON CONFLICT(archive_key) DO UPDATE SET
                        fingerprint = excluded.fingerprint, verdict = excluded.verdict, detail = excluded.detail
                    """,
                    results,
                ):
                    pass
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise

    async def mark_archive_matches(self, changes, *, review_only=False):
        if not changes:
            return set()
        changed = set()
        async with self._lock:
            try:
                await self._conn.execute("BEGIN IMMEDIATE")
                for status, reason, file_id in changes:
                    async with self._conn.execute("""
                        SELECT metadata FROM downloads
                        WHERE file_id = ? AND (status = 'possible_duplicate' OR (status = 'held' AND NOT ?))
                    """, (file_id, review_only)) as cursor:
                        row = await cursor.fetchone()
                    if row is None or (row["metadata"] and json.loads(row["metadata"]).get("duplicate_approved")):
                        continue
                    await self._conn.execute(
                        "UPDATE downloads SET status = ?, error_message = ? WHERE file_id = ?",
                        (status, reason, file_id),
                    )
                    changed.add(file_id)
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
        return changed

    async def approve_possible_duplicates(self, file_ids):
        count = 0
        async with self._lock:
            try:
                await self._conn.execute("BEGIN IMMEDIATE")
                for file_id in dict.fromkeys(file_ids):
                    async with self._conn.execute(
                        "SELECT metadata FROM downloads WHERE file_id = ? AND status = 'possible_duplicate'", (file_id,)
                    ) as cursor:
                        row = await cursor.fetchone()
                    if row is None:
                        continue
                    metadata = json.loads(row["metadata"]) if row["metadata"] else {}
                    metadata["duplicate_approved"] = True
                    await self._conn.execute(
                        "UPDATE downloads SET status = 'held', error_message = NULL, metadata = ? WHERE file_id = ?",
                        (json.dumps(metadata), file_id),
                    )
                    count += 1
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
        return count

    async def reconcile_queued_files(self, found, retargeted, sizes, partial_progress):
        async with self._lock:
            try:
                async with self._conn.executemany("""
                    UPDATE downloads
                    SET file_name = ?, download_path = ?, file_size = ?, downloaded_bytes = ?, progress = 100,
                        status = 'completed', error_message = NULL, completed_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status IN ('held', 'pending', 'paused', 'possible_duplicate')
                """, found) as cursor:
                    completed = cursor.rowcount
                async with self._conn.executemany("""
                    UPDATE downloads
                    SET file_name = ?, download_path = ?
                    WHERE id = ? AND status IN ('held', 'pending', 'paused', 'possible_duplicate')
                """, retargeted) as cursor:
                    moved = cursor.rowcount
                async with self._conn.executemany("""
                    UPDATE downloads SET file_size = ?
                    WHERE id = ? AND file_size IS NULL AND status IN ('held', 'pending', 'paused', 'possible_duplicate')
                """, sizes):
                    pass
                async with self._conn.executemany("""
                    UPDATE downloads
                    SET downloaded_bytes = ?, progress = ?
                    WHERE id = ? AND download_path = ?
                        AND status IN ('held', 'pending', 'paused', 'possible_duplicate')
                """, partial_progress):
                    pass
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
            return completed, moved

    async def update_progress(self, file_id: str, *, progress: float, downloaded_bytes: int, file_size: Optional[int] = None):
        """Update progress and the reported total size for a download."""
        async with self._lock:
            await self._conn.execute("""
                UPDATE downloads
                SET progress = ?, downloaded_bytes = ?, file_size = COALESCE(?, file_size)
                WHERE file_id = ?
            """, (progress, downloaded_bytes, file_size, file_id))
            await self._conn.commit()

    async def update_status(self, file_id: str, status: str,
                            error_message: Optional[str] = None):
        """Update status and timestamps."""
        async with self._lock:
            ts = None
            if status == "downloading":
                ts = "started_at"
            elif status in ("completed", "failed"):
                ts = "completed_at"

            if ts:
                await self._conn.execute(
                    f"""
                    UPDATE downloads
                    SET status = ?, error_message = ?, {ts} = CURRENT_TIMESTAMP
                    WHERE file_id = ?
                    """,
                    (status, error_message, file_id),
                )
            else:
                await self._conn.execute("""
                    UPDATE downloads
                    SET status = ?, error_message = ?
                    WHERE file_id = ?
                """, (status, error_message, file_id))

            await self._conn.commit()

            self.logger.info(f"{file_id} status → {status}")

    async def queue_retry(self, record_id: int) -> bool:
        async with self._lock:
            async with self._conn.execute("""
                UPDATE downloads
                SET status = 'pending', retry_count = retry_count + 1
                WHERE id = ? AND status = 'downloading'
            """, (record_id,)) as cursor:
                queued = cursor.rowcount == 1
            await self._conn.commit()
            return queued

    # --------------------------------------------------------------------------
    # READ METHODS
    # --------------------------------------------------------------------------

    async def get_download(self, file_id: str) -> Optional[DownloadRecord]:
        async with self._lock:
            async with self._conn.execute(
                "SELECT * FROM downloads WHERE file_id = ?", (file_id,)
            ) as cursor:
                row = await cursor.fetchone()
                return self._row_to_record(row) if row else None

    async def move_queued_destinations(self, destinations) -> int:
        async with self._lock:
            try:
                async with self._conn.executemany("""
                    UPDATE downloads
                    SET file_name = ?, download_path = ?, progress = ?, downloaded_bytes = ?
                    WHERE id = ? AND download_path = ?
                        AND status IN ('held', 'pending', 'paused', 'possible_duplicate', 'failed')
                """, destinations) as cursor:
                    changed = cursor.rowcount
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
            return changed

    async def recover_pending_downloads(self) -> List[DownloadRecord]:
        async with self._lock:
            async with self._conn.execute(
                "UPDATE downloads SET status = 'pending' WHERE status = 'downloading'"
            ):
                pass
            async with self._conn.execute("""
                SELECT * FROM downloads
                WHERE status = 'pending'
                ORDER BY created_at ASC
            """) as cursor:
                rows = await cursor.fetchall()
            await self._conn.commit()
            return [self._row_to_record(row) for row in rows]

    async def get_reserved_paths(self) -> Dict[str, str]:
        async with self._lock:
            async with self._conn.execute("""
                SELECT download_path, file_id FROM downloads
                WHERE status IN ('held', 'pending', 'downloading', 'paused', 'possible_duplicate') AND download_path IS NOT NULL
            """) as cursor:
                return {row["download_path"]: row["file_id"] for row in await cursor.fetchall()}

    async def get_all_downloads(self) -> List[DownloadRecord]:
        async with self._lock:
            async with self._conn.execute("""
                SELECT * FROM downloads
                ORDER BY created_at DESC
            """) as cursor:
                rows = await cursor.fetchall()
                return [self._row_to_record(r) for r in rows]

    # --------------------------------------------------------------------------
    # DELETE
    # --------------------------------------------------------------------------

    async def delete_download(self, file_id: str):
        async with self._lock:
            await self._conn.execute("DELETE FROM downloads WHERE file_id = ?", (file_id,))
            await self._conn.commit()
            self.logger.info(f"Deleted {file_id} from database.")

    async def delete_queued(self) -> int:
        async with self._lock:
            async with self._conn.execute("DELETE FROM downloads WHERE status IN ('held', 'pending', 'paused', 'possible_duplicate', 'failed')") as cursor:
                removed = cursor.rowcount
            await self._conn.commit()
            return removed

    async def delete_completed(self) -> int:
        async with self._lock:
            cursor = await self._conn.execute("""
                DELETE FROM downloads
                WHERE status IN ('completed', 'cancelled', 'skipped')
            """)
            await self._conn.commit()
            cnt = cursor.rowcount
            self.logger.info(f"Deleted {cnt} completed/cancelled rows.")
            return cnt
