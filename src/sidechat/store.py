"""Dual database store (tuned SQLite WAL + FTS5 locally, PostgreSQL pool for central servers)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from sidechat.models import AppSettings, ChatMessage, DocumentMeta, SessionSummary, TextChunk

_FTS_TERM_RE = re.compile(r"[a-zA-Z0-9]{2,}")


def default_data_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "data"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SideChatStore:
    """High-concurrency persistence supporting SQLite (WAL + FTS5) and PostgreSQL."""

    def __init__(self, db_path: Path | None = None, database_url: str | None = None) -> None:
        raw_url = (
            database_url
            or os.getenv("SIDECHAT_DATABASE_URL")
            or os.getenv("DATABASE_URL")
            or ""
        ).strip()
        self.database_url = raw_url
        self.is_postgres = raw_url.startswith(("postgres://", "postgresql://"))
        self.backend_name = "postgresql" if self.is_postgres else "sqlite"

        self._pg_pool = None
        self._pg_connect = None
        self._pg_dict_row = None
        self._local = threading.local()
        self._sqlite_conns: list[sqlite3.Connection] = []
        self._conn_lock = threading.Lock()

        if self.is_postgres:
            try:
                import psycopg  # type: ignore
                from psycopg.rows import dict_row  # type: ignore

                self._pg_connect = psycopg.connect
                self._pg_dict_row = dict_row
                try:
                    from psycopg_pool import ConnectionPool  # type: ignore

                    self._pg_pool = ConnectionPool(
                        conninfo=raw_url,
                        min_size=2,
                        max_size=int(os.getenv("SIDECHAT_DB_POOL_MAX", "20")),
                        kwargs={"row_factory": dict_row},
                    )
                except ImportError:
                    self._pg_pool = None
            except ImportError as exc:
                raise RuntimeError(
                    "PostgreSQL DATABASE_URL configured, but psycopg is not installed. "
                    "Install with: pip install 'sidechat-widget[postgres]'"
                ) from exc
            self.db_path = None
        else:
            self.db_path = db_path or (default_data_dir() / "sidechat.db")
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._init_schema()

    def close(self) -> None:
        with self._conn_lock:
            for c in self._sqlite_conns:
                try:
                    c.close()
                except Exception:
                    pass
            self._sqlite_conns.clear()
        if self._pg_pool is not None:
            try:
                self._pg_pool.close()
            except Exception:
                pass

    def _get_sqlite_conn(self) -> sqlite3.Connection:
        assert self.db_path is not None
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.Error:
                pass
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
        except sqlite3.OperationalError:
            pass
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA cache_size=-65536;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        self._local.conn = conn
        with self._conn_lock:
            self._sqlite_conns.append(conn)
        return conn

    @contextmanager
    def _conn(self) -> Iterator[Any]:
        if self.is_postgres:
            if self._pg_pool is not None:
                with self._pg_pool.connection() as conn:
                    try:
                        yield conn
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
            else:
                assert self._pg_connect is not None
                with self._pg_connect(self.database_url, row_factory=self._pg_dict_row) as conn:
                    try:
                        yield conn
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
            return

        conn = self._get_sqlite_conn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def _sql(self, query: str) -> str:
        return query.replace("?", "%s") if self.is_postgres else query

    def _q(self, conn: Any, query: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        return conn.execute(self._sql(query), params)

    def _ensure_column(self, conn: Any, table: str, col: str, ddl: str) -> None:
        if self.is_postgres:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}")
            return
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    def _init_schema(self) -> None:
        id_pk = "BIGSERIAL PRIMARY KEY" if self.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        blob_type = "BYTEA" if self.is_postgres else "BLOB"
        with self._conn() as conn:
            stmts = [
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
                    owner_id TEXT NOT NULL DEFAULT 'public',
                    created_at TEXT NOT NULL
                )
                """,
                f"""
                CREATE TABLE IF NOT EXISTS doc_blobs (
                    doc_id TEXT PRIMARY KEY,
                    index_json TEXT NOT NULL,
                    raw_bytes {blob_type},
                    FOREIGN KEY (doc_id) REFERENCES documents(doc_id) ON DELETE CASCADE
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    doc_ids_json TEXT NOT NULL DEFAULT '[]',
                    client_id TEXT NOT NULL DEFAULT 'default',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """,
                f"""
                CREATE TABLE IF NOT EXISTS messages (
                    id {id_pk},
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    thinking TEXT,
                    citations_json TEXT NOT NULL DEFAULT '[]',
                    mode TEXT NOT NULL DEFAULT 'offline',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """,
            ]
            for s in stmts:
                conn.execute(s)

            self._ensure_column(conn, "documents", "table_count", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "documents", "owner_id", "TEXT NOT NULL DEFAULT 'public'")
            self._ensure_column(conn, "documents", "created_at", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "sessions", "doc_ids_json", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column(conn, "sessions", "client_id", "TEXT NOT NULL DEFAULT 'default'")
            self._ensure_column(conn, "messages", "thinking", "TEXT")

            for idx_stmt in (
                "CREATE INDEX IF NOT EXISTS idx_documents_hash ON documents(file_hash)",
                "CREATE INDEX IF NOT EXISTS idx_documents_owner ON documents(owner_id, created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_sessions_client ON sessions(client_id, updated_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id)",
            ):
                conn.execute(idx_stmt)

            if self.is_postgres:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chunks (
                        id BIGSERIAL PRIMARY KEY,
                        doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                        page_number INTEGER NOT NULL,
                        section_label TEXT NOT NULL,
                        content TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chunks_tsv ON chunks "
                    "USING GIN (to_tsvector('english', section_label || ' ' || content))"
                )
            else:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                        doc_id UNINDEXED,
                        page_number UNINDEXED,
                        section_label,
                        content,
                        tokenize='porter unicode61'
                    )
                    """
                )

    def _row_to_doc(self, row: Any) -> DocumentMeta:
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
            owner_id=str(row["owner_id"] or "public"),
            created_at=str(row["created_at"]),
        )

    def add_document(
        self,
        doc: DocumentMeta,
        *,
        index_json: str | None = None,
        raw_bytes: bytes | None = None,
        chunks: list[TextChunk] | None = None,
    ) -> DocumentMeta:
        doc.created_at = doc.created_at or _now()
        doc.owner_id = doc.owner_id or "public"
        with self._conn() as conn:
            self._q(
                conn,
                """
                INSERT INTO documents (
                    doc_id, filename, file_ext, file_hash, file_size_bytes,
                    total_pages, chunk_count, table_count, stored_path, index_path,
                    starter_questions_json, owner_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    doc.owner_id,
                    doc.created_at,
                ),
            )
            if index_json is not None or raw_bytes is not None:
                self._q(
                    conn,
                    """
                    INSERT INTO doc_blobs (doc_id, index_json, raw_bytes) VALUES (?, ?, ?)
                    ON CONFLICT(doc_id) DO UPDATE SET
                        index_json = EXCLUDED.index_json,
                        raw_bytes = COALESCE(EXCLUDED.raw_bytes, doc_blobs.raw_bytes)
                    """,
                    (doc.doc_id, index_json or "{}", raw_bytes),
                )
            if chunks:
                target_tbl = "chunks" if self.is_postgres else "chunks_fts"
                sql = self._sql(f"INSERT INTO {target_tbl} (doc_id, page_number, section_label, content) VALUES (?, ?, ?, ?)")
                rows = [(doc.doc_id, ch.page_number, ch.section_label, ch.text) for ch in chunks]
                if self.is_postgres:
                    with conn.cursor() as cur:
                        cur.executemany(sql, rows)
                else:
                    conn.executemany(sql, rows)
        return doc

    def get_document(self, doc_id: str) -> DocumentMeta | None:
        with self._conn() as conn:
            row = self._q(conn, "SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
        return self._row_to_doc(row) if row else None

    def get_document_by_hash(self, file_hash: str, *, owner_id: str | None = None) -> DocumentMeta | None:
        with self._conn() as conn:
            if owner_id is not None:
                row = self._q(
                    conn,
                    "SELECT * FROM documents WHERE file_hash = ? AND owner_id IN ('public', ?) LIMIT 1",
                    (file_hash, owner_id),
                ).fetchone()
            else:
                row = self._q(conn, "SELECT * FROM documents WHERE file_hash = ? LIMIT 1", (file_hash,)).fetchone()
        return self._row_to_doc(row) if row else None

    def list_documents(self, *, client_id: str | None = None) -> list[DocumentMeta]:
        with self._conn() as conn:
            if client_id:
                rows = self._q(
                    conn,
                    "SELECT * FROM documents WHERE owner_id IN ('public', ?) ORDER BY created_at DESC",
                    (f"client:{client_id}",),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM documents ORDER BY created_at DESC").fetchall()
        return [self._row_to_doc(r) for r in rows]

    def get_document_index_json(self, doc_id: str) -> str | None:
        with self._conn() as conn:
            row = self._q(conn, "SELECT index_json FROM doc_blobs WHERE doc_id = ?", (doc_id,)).fetchone()
        return str(row["index_json"]) if row and row["index_json"] else None

    def get_document_raw_bytes(self, doc_id: str) -> bytes | None:
        with self._conn() as conn:
            row = self._q(conn, "SELECT raw_bytes FROM doc_blobs WHERE doc_id = ?", (doc_id,)).fetchone()
        return bytes(row["raw_bytes"]) if row and row["raw_bytes"] is not None else None

    def delete_document(self, doc_id: str) -> DocumentMeta | None:
        existing = self.get_document(doc_id)
        if not existing:
            return None
        with self._conn() as conn:
            if not self.is_postgres:
                self._q(conn, "DELETE FROM chunks_fts WHERE doc_id = ?", (doc_id,))
            self._q(conn, "DELETE FROM documents WHERE doc_id = ?", (doc_id,))
        return existing

    def search_chunks_fts(self, doc_id: str, query: str, limit: int = 12) -> list[dict[str, Any]]:
        terms = _FTS_TERM_RE.findall(query)
        if not terms:
            return []
        with self._conn() as conn:
            if self.is_postgres:
                rows = self._q(
                    conn,
                    """
                    SELECT page_number, section_label, content,
                           ts_rank_cd(to_tsvector('english', section_label || ' ' || content), plainto_tsquery('english', ?)) AS rank
                    FROM chunks
                    WHERE doc_id = ?
                      AND to_tsvector('english', section_label || ' ' || content) @@ plainto_tsquery('english', ?)
                    ORDER BY rank DESC
                    LIMIT ?
                    """,
                    (query, doc_id, query, limit),
                ).fetchall()
            else:
                fts_expr = " OR ".join(f'"{t}"' for t in dict.fromkeys(terms[:8]))
                try:
                    rows = self._q(
                        conn,
                        """
                        SELECT page_number, section_label, content, bm25(chunks_fts) AS rank
                        FROM chunks_fts
                        WHERE doc_id = ? AND chunks_fts MATCH ?
                        ORDER BY rank ASC
                        LIMIT ?
                        """,
                        (doc_id, fts_expr, limit),
                    ).fetchall()
                except sqlite3.OperationalError:
                    return []
        return [
            {
                "page_number": int(r["page_number"]),
                "section_label": str(r["section_label"]),
                "content": str(r["content"]),
            }
            for r in rows
        ]

    # ─── Multi-Session Chat Threads ───────────────────────────────────────────

    def create_session(
        self, title: str = "New Chat", doc_ids: list[str] | None = None, *, client_id: str = "default"
    ) -> SessionSummary:
        sid = uuid.uuid4().hex[:12]
        now = _now()
        clean_title = title.strip()[:70] or "New Chat"
        ids = list(dict.fromkeys(doc_ids or []))
        cid = (client_id or "default").strip()[:64]
        with self._conn() as conn:
            self._q(
                conn,
                "INSERT INTO sessions (id, title, doc_ids_json, client_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (sid, clean_title, json.dumps(ids), cid, now, now),
            )
        return SessionSummary(id=sid, title=clean_title, doc_ids=ids, client_id=cid, updated_at=now, message_count=0)

    def get_session(self, session_id: str, *, client_id: str | None = None) -> SessionSummary | None:
        with self._conn() as conn:
            if client_id is not None:
                row = self._q(
                    conn,
                    """
                    SELECT s.id, s.title, s.doc_ids_json, s.client_id, s.updated_at, COUNT(m.id) AS msg_count
                    FROM sessions s
                    LEFT JOIN messages m ON m.session_id = s.id
                    WHERE s.id = ? AND s.client_id = ?
                    GROUP BY s.id, s.title, s.doc_ids_json, s.client_id, s.updated_at
                    """,
                    (session_id, client_id),
                ).fetchone()
            else:
                row = self._q(
                    conn,
                    """
                    SELECT s.id, s.title, s.doc_ids_json, s.client_id, s.updated_at, COUNT(m.id) AS msg_count
                    FROM sessions s
                    LEFT JOIN messages m ON m.session_id = s.id
                    WHERE s.id = ?
                    GROUP BY s.id, s.title, s.doc_ids_json, s.client_id, s.updated_at
                    """,
                    (session_id,),
                ).fetchone()
        if not row:
            return None
        return SessionSummary(
            id=str(row["id"]),
            title=str(row["title"]),
            doc_ids=json.loads(row["doc_ids_json"] or "[]"),
            client_id=str(row["client_id"] or "default"),
            updated_at=str(row["updated_at"]),
            message_count=int(row["msg_count"]),
        )

    def list_sessions(self, limit: int = 50, *, client_id: str | None = None) -> list[SessionSummary]:
        with self._conn() as conn:
            if client_id is not None:
                rows = self._q(
                    conn,
                    """
                    SELECT s.id, s.title, s.doc_ids_json, s.client_id, s.updated_at, COUNT(m.id) AS msg_count
                    FROM sessions s
                    LEFT JOIN messages m ON m.session_id = s.id
                    WHERE s.client_id = ?
                    GROUP BY s.id, s.title, s.doc_ids_json, s.client_id, s.updated_at
                    ORDER BY s.updated_at DESC
                    LIMIT ?
                    """,
                    (client_id, limit),
                ).fetchall()
            else:
                rows = self._q(
                    conn,
                    """
                    SELECT s.id, s.title, s.doc_ids_json, s.client_id, s.updated_at, COUNT(m.id) AS msg_count
                    FROM sessions s
                    LEFT JOIN messages m ON m.session_id = s.id
                    GROUP BY s.id, s.title, s.doc_ids_json, s.client_id, s.updated_at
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
                client_id=str(r["client_id"] or "default"),
                updated_at=str(r["updated_at"]),
                message_count=int(r["msg_count"]),
            )
            for r in rows
        ]

    def update_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        doc_ids: list[str] | None = None,
        client_id: str | None = None,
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
        where = "WHERE id = ?"
        if client_id is not None:
            where += " AND client_id = ?"
            params.append(client_id)
        with self._conn() as conn:
            self._q(conn, f"UPDATE sessions SET {', '.join(fields)} {where}", params)

    def delete_session(self, session_id: str, *, client_id: str | None = None) -> None:
        with self._conn() as conn:
            if client_id is not None:
                self._q(conn, "DELETE FROM sessions WHERE id = ? AND client_id = ?", (session_id, client_id))
            else:
                self._q(conn, "DELETE FROM sessions WHERE id = ?", (session_id,))

    def session_exists(self, session_id: str, *, client_id: str | None = None) -> bool:
        return self.get_session(session_id, client_id=client_id) is not None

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
            if self.is_postgres:
                row = self._q(
                    conn,
                    "INSERT INTO messages (session_id, role, content, thinking, citations_json, mode, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (session_id, role, content, thinking, json.dumps(c_list, ensure_ascii=False), mode, now),
                ).fetchone()
                msg_id = int(row["id"])
            else:
                cur = self._q(
                    conn,
                    "INSERT INTO messages (session_id, role, content, thinking, citations_json, mode, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (session_id, role, content, thinking, json.dumps(c_list, ensure_ascii=False), mode, now),
                )
                msg_id = int(cur.lastrowid)
            self._q(conn, "UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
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
            rows = self._q(conn, "SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC", (session_id,)).fetchall()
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
        payload = json.dumps(settings.to_dict(mask_key=False), ensure_ascii=False)
        with self._conn() as conn:
            self._q(
                conn,
                "INSERT INTO settings (key, value) VALUES ('app_settings', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value",
                (payload,),
            )
