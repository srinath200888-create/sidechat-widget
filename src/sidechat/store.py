"""SQLite persistence for SideChat documents, multi-session chat threads, and settings."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from sidechat.models import AppSettings, ChatMessage, DocumentMeta, SessionSummary


def default_data_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "data"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SideChatStore:
    """Thread-safe local SQLite storage with automatic forward schema migration."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or (default_data_dir() / "sidechat.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _ensure_column(self, conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    doc_id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    file_ext TEXT NOT NULL,
                    file_hash TEXT NOT NULL,
                    file_size_bytes INTEGER NOT NULL,
                    total_pages INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL,
                    table_count INTEGER NOT NULL DEFAULT 0,
                    stored_path TEXT NOT NULL,
                    index_path TEXT NOT NULL,
                    starter_questions_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    doc_ids_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    thinking TEXT,
                    citations_json TEXT NOT NULL DEFAULT '[]',
                    mode TEXT NOT NULL DEFAULT 'offline',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            self._ensure_column(conn, "documents", "table_count", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "sessions", "doc_ids_json", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column(conn, "messages", "thinking", "TEXT")

    def _row_to_doc(self, row: sqlite3.Row) -> DocumentMeta:
        return DocumentMeta(
            doc_id=str(row["doc_id"]),
            filename=str(row["filename"]),
            file_ext=str(row["file_ext"]),
            file_hash=str(row["file_hash"]),
            file_size_bytes=int(row["file_size_bytes"]),
            total_pages=int(row["total_pages"]),
            chunk_count=int(row["chunk_count"]),
            table_count=int(row["table_count"] or 0),
            stored_path=str(row["stored_path"]),
            index_path=str(row["index_path"]),
            starter_questions=json.loads(row["starter_questions_json"] or "[]"),
            created_at=str(row["created_at"]),
        )

    def add_document(self, doc: DocumentMeta) -> DocumentMeta:
        doc.created_at = doc.created_at or _now()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO documents (
                    doc_id, filename, file_ext, file_hash, file_size_bytes,
                    total_pages, chunk_count, table_count, stored_path, index_path,
                    starter_questions_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc.doc_id,
                    doc.filename,
                    doc.file_ext,
                    doc.file_hash,
                    doc.file_size_bytes,
                    doc.total_pages,
                    doc.chunk_count,
                    doc.table_count,
                    doc.stored_path,
                    doc.index_path,
                    json.dumps(doc.starter_questions, ensure_ascii=False),
                    doc.created_at,
                ),
            )
        return doc

    def get_document(self, doc_id: str) -> DocumentMeta | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
        return self._row_to_doc(row) if row else None

    def get_document_by_hash(self, file_hash: str) -> DocumentMeta | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM documents WHERE file_hash = ? LIMIT 1", (file_hash,)).fetchone()
        return self._row_to_doc(row) if row else None

    def list_documents(self) -> list[DocumentMeta]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM documents ORDER BY created_at DESC").fetchall()
        return [self._row_to_doc(r) for r in rows]

    def delete_document(self, doc_id: str) -> DocumentMeta | None:
        existing = self.get_document(doc_id)
        if not existing:
            return None
        with self._conn() as conn:
            conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
        return existing

    # ─── Multi-Session Chat Threads ───────────────────────────────────────────

    def create_session(self, title: str = "New Chat", doc_ids: list[str] | None = None) -> SessionSummary:
        sid = uuid.uuid4().hex[:12]
        now = _now()
        clean_title = title.strip()[:70] or "New Chat"
        ids = list(dict.fromkeys(doc_ids or []))
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO sessions (id, title, doc_ids_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (sid, clean_title, json.dumps(ids), now, now),
            )
        return SessionSummary(id=sid, title=clean_title, doc_ids=ids, updated_at=now, message_count=0)

    def get_session(self, session_id: str) -> SessionSummary | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT s.id, s.title, s.doc_ids_json, s.updated_at, COUNT(m.id) AS msg_count
                FROM sessions s
                LEFT JOIN messages m ON m.session_id = s.id
                WHERE s.id = ?
                GROUP BY s.id
                """,
                (session_id,),
            ).fetchone()
        if not row:
            return None
        return SessionSummary(
            id=str(row["id"]),
            title=str(row["title"]),
            doc_ids=json.loads(row["doc_ids_json"] or "[]"),
            updated_at=str(row["updated_at"]),
            message_count=int(row["msg_count"]),
        )

    def list_sessions(self, limit: int = 50) -> list[SessionSummary]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT s.id, s.title, s.doc_ids_json, s.updated_at, COUNT(m.id) AS msg_count
                FROM sessions s
                LEFT JOIN messages m ON m.session_id = s.id
                GROUP BY s.id
                ORDER BY s.updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            SessionSummary(
                id=str(r["id"]),
                title=str(r["title"]),
                doc_ids=json.loads(r["doc_ids_json"] or "[]"),
                updated_at=str(r["updated_at"]),
                message_count=int(r["msg_count"]),
            )
            for r in rows
        ]

    def update_session(
        self, session_id: str, *, title: str | None = None, doc_ids: list[str] | None = None
    ) -> None:
        fields = ["updated_at = ?"]
        params: list[Any] = [_now()]
        if title is not None:
            fields.append("title = ?")
            params.append(title.strip()[:70] or "New Chat")
        if doc_ids is not None:
            fields.append("doc_ids_json = ?")
            params.append(json.dumps(list(dict.fromkeys(doc_ids))))
        params.append(session_id)
        with self._conn() as conn:
            conn.execute(f"UPDATE sessions SET {', '.join(fields)} WHERE id = ?", params)

    def delete_session(self, session_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    def session_exists(self, session_id: str) -> bool:
        return self.get_session(session_id) is not None

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        thinking: str | None = None,
        citations: list[dict[str, Any]] | None = None,
        mode: str = "offline",
    ) -> ChatMessage:
        now = _now()
        c_list = citations or []
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO messages (session_id, role, content, thinking, citations_json, mode, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, role, content, thinking, json.dumps(c_list, ensure_ascii=False), mode, now),
            )
            conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            msg_id = int(cur.lastrowid)
        return ChatMessage(
            id=msg_id,
            session_id=session_id,
            role=role,
            content=content,
            thinking=thinking,
            citations=c_list,
            mode=mode,
            created_at=now,
        )

    def get_messages(self, session_id: str) -> list[ChatMessage]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC", (session_id,)
            ).fetchall()
        return [
            ChatMessage(
                id=int(r["id"]),
                session_id=str(r["session_id"]),
                role=str(r["role"]),
                content=str(r["content"]),
                thinking=r["thinking"],
                citations=json.loads(r["citations_json"] or "[]"),
                mode=str(r["mode"] or "offline"),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    # ─── Settings ─────────────────────────────────────────────────────────────

    def has_saved_settings(self) -> bool:
        with self._conn() as conn:
            row = conn.execute("SELECT 1 FROM settings WHERE key = 'app_settings'").fetchone()
        return row is not None

    def load_settings(self) -> AppSettings:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = 'app_settings'").fetchone()
        if not row:
            return AppSettings()
        try:
            return AppSettings.from_dict(json.loads(str(row["value"])))
        except Exception:
            return AppSettings()

    def save_settings(self, settings: AppSettings) -> None:
        settings.sync_active_profile()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('app_settings', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(settings.to_dict(mask_key=False), ensure_ascii=False),),
            )
