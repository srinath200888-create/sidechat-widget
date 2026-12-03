"""End-to-end backend, SQLite migration, RAG tables, sessions, CORS, and SideChat Studio tests."""

from __future__ import annotations

import io
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace

import docx
from fastapi.testclient import TestClient
from fpdf import FPDF

from sidechat.app import create_app
from sidechat.llm import ServerStatus, check_server, split_thinking
from sidechat.models import AppSettings
from sidechat.pdf_rag import HybridRetriever, parse_document_bytes, render_pdf_page_png
from sidechat.store import SideChatStore


def _pdf_bytes() -> bytes:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.multi_cell(0, 8, "SideChat Policy 2026.\nSupport SLA is 15 minutes for Priority-1 tickets.")
    pdf.add_page()
    pdf.set_font("Helvetica", size=11)
    for row in [["SKU", "Units", "Status"], ["SKU-904B", "845", "PASS"], ["SKU-775", "610", "REVIEW"]]:
        for c in row:
            pdf.cell(45, 9, c, border=1)
        pdf.ln()
    return bytes(pdf.output())


def _docx_bytes() -> bytes:
    d = docx.Document()
    d.add_heading("Deployment Guide", 1)
    d.add_paragraph("Embed widget.js via one script tag with CORS enabled.")
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Tier"
    tbl.cell(0, 1).text = "SLA"
    tbl.cell(1, 0).text = "Enterprise"
    tbl.cell(1, 1).text = "15m"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_parsing_rag_and_lms_auth(tmp_path: Path, monkeypatch) -> None:
    pdf_raw = _pdf_bytes()
    pdf_idx = parse_document_bytes(pdf_raw, "guide.pdf", doc_id="d1")
    assert pdf_idx.total_pages == 2
    assert "SKU-904B" in pdf_idx.page_texts[2]
    assert pdf_idx.tables, "Expected structured table extracted from bordered PDF table"

    pdf_file = tmp_path / "guide.pdf"
    pdf_file.write_bytes(pdf_raw)
    assert render_pdf_page_png(pdf_file, 2).startswith(b"\x89PNG")

    docx_idx = parse_document_bytes(_docx_bytes(), "embed.docx", doc_id="d2")
    assert docx_idx.tables and docx_idx.tables[0].columns == ["Tier", "SLA"]

    ctx = HybridRetriever([pdf_idx, docx_idx]).search("What is SKU-775 status?", top_k=3)
    assert ctx.citations and ctx.citations[0].doc_id == "d1"

    tbl_ctx = HybridRetriever([pdf_idx, docx_idx]).search("Enterprise SLA", top_k=2, tables_first=True)
    assert tbl_ctx.tables

    # Legacy dummy token 'lm-studio' is sanitized cleanly
    cleaned = AppSettings.from_dict(
        {
            "active_mode": "local",
            "local_profile": {"provider_preset": "lmstudio", "base_url": "http://127.0.0.1:1234/v1", "api_key": "lm-studio"},
        }
    )
    assert cleaned.local_profile.api_key == ""

    class _FailAuth:
        class models:
            @staticmethod
            def list():
                raise RuntimeError("Error code: 401 - Unauthorized")

    monkeypatch.setattr("sidechat.llm.create_client", lambda *_a, **_k: _FailAuth())
    st = check_server(cleaned, timeout=1.0)
    assert st.online is False and st.auth_required is True


def test_sqlite_forward_migration_from_v0_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE documents (
                doc_id TEXT PRIMARY KEY, filename TEXT NOT NULL, file_ext TEXT NOT NULL,
                file_hash TEXT NOT NULL, file_size INTEGER NOT NULL, total_pages INTEGER NOT NULL,
                total_chunks INTEGER NOT NULL, stored_path TEXT NOT NULL, index_path TEXT NOT NULL,
                starter_questions_json TEXT NOT NULL, uploaded_at TEXT NOT NULL
            );
            CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
                content TEXT NOT NULL, citations_json TEXT NOT NULL, mode TEXT NOT NULL, created_at TEXT NOT NULL
            );
            INSERT INTO sessions (id, title, created_at, updated_at)
            VALUES ('legacy-s1', 'Legacy Thread', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            INSERT INTO messages (session_id, role, content, citations_json, mode, created_at)
            VALUES ('legacy-s1', 'user', 'Hello legacy', '[]', 'offline', '2026-01-01T00:00:00Z');
            """
        )

    store = SideChatStore(db_path)
    sessions = store.list_sessions()
    assert len(sessions) == 1
    assert sessions[0].id == "legacy-s1"
    assert sessions[0].message_count == 1
    assert sessions[0].doc_ids == []
    msgs = store.get_messages("legacy-s1")
    assert len(msgs) == 1 and msgs[0].thinking is None


def test_widget_server_cors_upload_and_streaming_chat(tmp_path: Path, monkeypatch) -> None:
    app = create_app(data_dir=tmp_path / "data")
    client = TestClient(app)

    # Studio page, favicon, /widget.js, and open CORS header check
    studio = client.get("/")
    assert studio.status_code == 200 and "/widget.js" in studio.text
    assert client.get("/favicon.ico").status_code == 200

    wjs = client.get("/widget.js", headers={"Origin": "https://example.com"})
    assert wjs.status_code == 200
    assert wjs.headers.get("access-control-allow-origin") == "*"
    assert "attachShadow" in wjs.text

    # Upload PDF & check page image, outline, search, and tables export
    up = client.post("/api/documents/upload", files={"file": ("guide.pdf", _pdf_bytes(), "application/pdf")})
    assert up.status_code == 200
    doc_id = up.json()["document"]["doc_id"]

    img = client.get(f"/api/documents/{doc_id}/pages/2/image")
    assert img.status_code == 200 and img.content.startswith(b"\x89PNG")

    outline = client.get(f"/api/documents/{doc_id}/outline")
    assert outline.status_code == 200 and outline.json()["total_pages"] == 2

    search = client.get(f"/api/documents/{doc_id}/search", params={"q": "SKU-775"})
    assert search.status_code == 200 and search.json()["hits"][0]["page_number"] == 2

    tbls = client.get(f"/api/documents/{doc_id}/tables")
    assert tbls.status_code == 200 and len(tbls.json()["tables"]) >= 1
    tid = tbls.json()["tables"][0]["table_id"]

    csv_exp = client.get(f"/api/documents/{doc_id}/tables/{tid}/export", params={"format": "csv"})
    assert csv_exp.status_code == 200 and b"SKU-775" in csv_exp.content
    json_exp = client.get(f"/api/documents/{doc_id}/tables/{tid}/export", params={"format": "json"})
    assert json_exp.status_code == 200 and b"SKU-775" in json_exp.content
    zip_exp = client.get(f"/api/documents/{doc_id}/tables/export-zip")
    assert zip_exp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zip_exp.content)) as zf:
        assert zf.namelist()

    # Offline fallback chat
    monkeypatch.setattr(
        "sidechat.app.check_server",
        lambda s, timeout=2.0: ServerStatus(online=False, provider_preset=s.provider_preset, models=[], error="API key needed"),
    )
    off = client.post("/api/chat", json={"message": "What is SKU-775?", "tables_first": True})
    assert off.status_code == 200
    assert "event: meta" in off.text and "SKU-775" in off.text
    assert client.get("/api/health").json()["ok"] is True

    # Online mocked LLM streaming with <think> block + dual profile persistence
    monkeypatch.setattr(
        "sidechat.app.check_server",
        lambda s, timeout=2.0: ServerStatus(online=True, provider_preset=s.provider_preset, models=["gemini-2.5-flash"]),
    )
    saved = client.put(
        "/api/settings",
        json={
            "active_mode": "online",
            "provider_preset": "gemini",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
            "api_key": "AIzaSecretTestKey9999",
            "chat_model": "gemini-2.5-flash",
            "top_k": 5,
            "temperature": 0.2,
        },
    )
    assert saved.status_code == 200
    assert saved.json()["settings"]["api_key_masked"] == "AIza...9999"

    client.post("/api/mode", json={"active_mode": "local"})
    back = client.post("/api/mode", json={"active_mode": "online"})
    assert back.json()["settings"]["api_key_masked"] == "AIza...9999"

    stream_chunks = [
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="<think>Checking row 2</think>SKU-775 is REVIEW [Source 1]."))])
    ]
    monkeypatch.setattr(
        "sidechat.app.create_client",
        lambda *_a, **_k: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kw: iter(stream_chunks)))
        ),
    )
    created = client.post("/api/sessions", json={"title": "Audit Thread", "doc_ids": [doc_id]})
    assert created.status_code == 200
    sess_id = created.json()["session"]["id"]

    chat_res = client.post("/api/chat", json={"message": "Status of SKU-775?", "session_id": sess_id})
    assert chat_res.status_code == 200
    assert "SKU-775 is REVIEW" in chat_res.text

    # Session detail, thinking extraction, rename, Markdown export & delete
    sess_data = client.get(f"/api/sessions/{sess_id}").json()
    bot_msg = sess_data["messages"][-1]
    assert bot_msg["thinking"] == "Checking row 2"
    assert bot_msg["content"] == "SKU-775 is REVIEW [Source 1]."

    renamed = client.patch(f"/api/sessions/{sess_id}", json={"title": "SKU-775 Audit"})
    assert renamed.status_code == 200 and renamed.json()["session"]["title"] == "SKU-775 Audit"

    md_exp = client.get(f"/api/sessions/{sess_id}/export")
    assert md_exp.status_code == 200 and "SKU-775 Audit" in md_exp.text and "SKU-775 is REVIEW" in md_exp.text

    assert client.delete(f"/api/sessions/{sess_id}").status_code == 200
    assert client.delete(f"/api/documents/{doc_id}").status_code == 200


def test_split_thinking_and_upload_size_limit(tmp_path: Path, monkeypatch) -> None:
    think, ans = split_thinking("<think>step A</think>\nFinal line")
    assert think == "step A" and ans == "Final line"

    monkeypatch.setenv("SIDECHAT_MAX_UPLOAD_MB", "1")
    app = create_app(data_dir=tmp_path / "cap_data")
    client = TestClient(app)
    oversized = b"x" * (1024 * 1024 + 128)
    res = client.post("/api/documents/upload", files={"file": ("big.txt", oversized, "text/plain")})
    assert res.status_code == 413
