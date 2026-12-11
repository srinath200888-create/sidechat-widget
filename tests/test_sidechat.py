"""End-to-end backend, SQLite migration, RAG tables, sessions, CORS, and SideChat Studio tests."""

from __future__ import annotations

import io
import sqlite3
import sys
import zipfile
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import docx
import pymupdf
import pytest
from fastapi.testclient import TestClient
from fpdf import FPDF

from sidechat.app import create_app
from sidechat.llm import ServerStatus, build_data_reply, build_messages, check_server, normalize_base_url, split_thinking, stream_answer
from sidechat.models import AppSettings
from sidechat.pdf_rag import HybridRetriever, _extract_column_ordered_text, parse_document_bytes, render_pdf_page_png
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

    # data_only=True bypasses remote LLM completely & computes instant data + table reply
    monkeypatch.setattr(
        "sidechat.app.create_client",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Remote LLM must not be called in data_only mode")),
    )
    data_res = client.post(
        "/api/chat",
        json={"message": "Total units for SKU-775?", "session_id": sess_id, "tables_first": True, "data_only": True},
    )
    assert data_res.status_code == 200
    assert "Data-Based Answer" in data_res.text and "SKU-775" in data_res.text and "sum=" in data_res.text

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


def test_db_blob_worker_failover_fts5_and_response_cache(tmp_path: Path) -> None:
    data_dir = tmp_path / "cluster"
    app1 = create_app(data_dir=data_dir)
    c1 = TestClient(app1)
    up = c1.post("/api/documents/upload", files={"file": ("guide.pdf", _pdf_bytes(), "application/pdf")})
    assert up.status_code == 200
    doc = up.json()["document"]

    # Simulate another central-server worker that lacks worker 1's local upload/index files
    Path(doc["stored_path"]).unlink()
    Path(doc["index_path"]).unlink()

    app2 = create_app(data_dir=data_dir)
    c2 = TestClient(app2)
    img = c2.get(f"/api/documents/{doc['doc_id']}/pages/2/image")
    assert img.status_code == 200 and img.content.startswith(b"\x89PNG")

    srch = c2.get(f"/api/documents/{doc['doc_id']}/search", params={"q": "SKU-775"})
    assert srch.status_code == 200 and srch.json()["hits"][0]["page_number"] == 2

    r1 = c2.post("/api/chat", json={"message": "What is SKU-775?", "data_only": True})
    r2 = c2.post("/api/chat", json={"message": "What is SKU-775?", "data_only": True})
    assert r1.status_code == 200 and r2.status_code == 200
    assert "x-response-time-ms" in {k.lower() for k in r2.headers}
    assert '"cache_hit": true' in r2.text

    app1.state.store.close()
    app2.state.store.close()


def test_central_server_admin_isolation_and_rate_limit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SIDECHAT_ADMIN_KEY", "super-admin-token")
    monkeypatch.setenv("SIDECHAT_RATE_LIMIT_RPM", "1")
    app = create_app(data_dir=tmp_path / "central")
    client = TestClient(app)

    # Visitors cannot alter global AI settings or upload when admin-locked
    assert client.put("/api/settings", json={"active_mode": "offline"}).status_code == 403
    assert client.post("/api/documents/upload", files={"file": ("a.pdf", _pdf_bytes(), "application/pdf")}).status_code == 403
    anon_health = client.get("/api/health").json()
    assert anon_health["central_mode"] is True and anon_health["is_admin"] is False
    assert "api_key_masked" not in anon_health["settings"]

    # Admin can upload shared KB PDF & check settings
    adm_hdr = {"X-Admin-Key": "super-admin-token"}
    assert client.post("/api/admin/verify", headers=adm_hdr).status_code == 200
    up = client.post(
        "/api/documents/upload",
        headers=adm_hdr,
        files={"file": ("shared.pdf", _pdf_bytes(), "application/pdf")},
    )
    assert up.status_code == 200
    doc_id = up.json()["document"]["doc_id"]

    # Visitor A and Visitor B have strictly isolated chat sessions on the same server
    res_a = client.post(
        "/api/chat",
        headers={"X-SideChat-Client": "visitor-a"},
        json={"message": "SKU-775 status?", "data_only": True},
    )
    assert res_a.status_code == 200
    sess_a = client.get("/api/sessions", headers={"X-SideChat-Client": "visitor-a"}).json()["sessions"]
    assert len(sess_a) == 1
    assert client.get("/api/sessions", headers={"X-SideChat-Client": "visitor-b"}).json()["sessions"] == []
    assert client.delete(f"/api/documents/{doc_id}", headers={"X-SideChat-Client": "visitor-b"}).status_code == 403

    # Rate limiter blocks burst abuse cleanly with 429 + Retry-After
    statuses = [
        client.post(
            "/api/chat",
            headers={"X-SideChat-Client": "visitor-burst"},
            json={"message": "hello", "data_only": True},
        ).status_code
        for _ in range(7)
    ]
    assert 429 in statuses
    app.state.store.close()


def test_postgres_dialect_adapter(monkeypatch) -> None:
    executed: list[tuple[str, Any]] = []

    class _FakeCursor:
        def __init__(self, sql: str) -> None:
            self.sql = sql

        def fetchone(self):
            if "RETURNING id" in self.sql:
                return {"id": 99}
            return None

        def fetchall(self):
            return []

    class _FakeConn:
        def execute(self, sql: str, params=()):
            executed.append((sql, params))
            return _FakeCursor(sql)

        def commit(self) -> None:
            pass

        def rollback(self) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    fake_psycopg = ModuleType("psycopg")
    fake_psycopg.connect = lambda *_a, **_k: _FakeConn()  # type: ignore[attr-defined]
    fake_rows = ModuleType("psycopg.rows")
    fake_rows.dict_row = object()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    monkeypatch.setitem(sys.modules, "psycopg.rows", fake_rows)
    monkeypatch.delitem(sys.modules, "psycopg_pool", raising=False)

    pg_store = SideChatStore(database_url="postgresql://user:pass@localhost:5432/sidechat")
    assert pg_store.is_postgres and pg_store.backend_name == "postgresql"
    assert any("BIGSERIAL PRIMARY KEY" in s for s, _ in executed)
    assert any("GIN (to_tsvector" in s for s, _ in executed)
    msg = pg_store.add_message("s1", "user", "hi")
    assert msg.id == 99
    assert any("%s" in s and "RETURNING id" in s for s, _ in executed)


def test_url_normalization_null_stream_guard_and_zero_text_reply() -> None:
    assert normalize_base_url("http://127.0.0.1:1234", "lmstudio") == "http://127.0.0.1:1234/v1"
    assert normalize_base_url("http://127.0.0.1:1234/v1/", "lmstudio") == "http://127.0.0.1:1234/v1"
    assert (
        normalize_base_url("https://generativelanguage.googleapis.com/v1beta/openai/", "gemini")
        == "https://generativelanguage.googleapis.com/v1beta/openai/"
    )

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kw: None))
    )
    with pytest.raises(RuntimeError, match="Empty stream"):
        list(stream_answer(fake_client, "m1", "hello"))  # type: ignore[arg-type]

    msg = build_data_reply(None, "Summarize", doc_names=["scan.pdf"], zero_text_docs=True)
    assert "No Embedded Text Layer Found" in msg


def test_hundred_page_pdf_and_scanned_ocr_fallback() -> None:
    doc = pymupdf.open()
    for i in range(1, 105):
        p = doc.new_page(width=595, height=842)
        p.insert_text((50, 70), f"Page {i} Contract Clause CL-{i:03d}: SLA is 15 minutes.", fontsize=11)
        if i % 20 == 0:
            for r_i, row in enumerate([["Item", "Cost"], [f"CL-{i}", f"{i * 10}"]]):
                for c_i, cell in enumerate(row):
                    rect = pymupdf.Rect(50 + c_i * 90, 110 + r_i * 22, 140 + c_i * 90, 132 + r_i * 22)
                    p.draw_rect(rect, color=(0.2, 0.2, 0.2), width=0.7)
                    p.insert_text((rect.x0 + 4, rect.y0 + 15), cell, fontsize=9)
    idx_104 = parse_document_bytes(doc.tobytes(), "hundred_plus.pdf", doc_id="d104")
    doc.close()
    assert idx_104.total_pages == 104
    assert len(idx_104.chunks) >= 104
    assert len(idx_104.tables) == 5

    # Pure raster image-only PDF page (zero embedded text layer)
    src = pymupdf.open()
    sp = src.new_page(width=595, height=842)
    sp.insert_text((60, 120), "Scanned Memo Reference RSK-99 Budget Total 4500", fontsize=16)
    pix = sp.get_pixmap(dpi=135, alpha=False)
    img_doc = pymupdf.open()
    ip = img_doc.new_page(width=595, height=842)
    ip.insert_image(ip.rect, stream=pix.tobytes("png"))
    scanned_bytes = img_doc.tobytes()
    src.close()
    img_doc.close()

    idx_scan = parse_document_bytes(scanned_bytes, "scanned_memo.pdf", doc_id="dscan")
    assert idx_scan.total_pages == 1
    if sys.platform == "win32":
        assert len(idx_scan.chunks) >= 1
        assert "Budget" in idx_scan.page_texts[1] or "Scanned" in idx_scan.page_texts[1]


def test_multicolumn_pdf_reading_order() -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    # Spanning title
    page.insert_text((50, 55), "Chapter 1: Parallel Distributed Engines", fontsize=15)
    # Left column (x=50..270) at y=110..210
    page.insert_text((50, 110), "Left column starts explaining the storage", fontsize=10)
    page.insert_text((50, 128), "engine internals and page caching layout.", fontsize=10)
    page.insert_text((50, 160), "Left column second paragraph completes", fontsize=10)
    page.insert_text((50, 178), "before the right column begins.", fontsize=10)
    # Right column (x=315..545) at identical y=110..210
    page.insert_text((315, 110), "Right column begins only after left", fontsize=10)
    page.insert_text((315, 128), "paragraphs finish cleanly in reading order.", fontsize=10)
    page.insert_text((315, 160), "Right column second block discusses", fontsize=10)
    page.insert_text((315, 178), "query planning and cost models.", fontsize=10)

    col_txt = _extract_column_ordered_text(page)
    idx = parse_document_bytes(doc.tobytes(), "twocol_book.pdf", doc_id="d2col")
    doc.close()

    txt = idx.page_texts[1]
    assert "Left column starts" in col_txt
    assert txt.index("Left column second paragraph") < txt.index("Right column begins only after")
    assert txt.index("before the right column begins") < txt.index("Right column second block")


def test_large_book_toc_broad_overview_and_combined_docs(tmp_path: Path) -> None:
    doc = pymupdf.open()
    toc_entries: list[list[Any]] = []
    chapters = [
        (1, "Chapter 1: Foundations", "Foundations cover deterministic indexing across massive books."),
        (25, "Chapter 2: Column Layouts", "Column layouts require XY-cut ordering around gutters."),
        (50, "Chapter 3: Table Pipelines", "Table pipelines parse rows, columns, and financial ledgers."),
        (75, "Chapter 4: Distributed Scale", "Distributed nodes replicate cached SQLite snapshots."),
        (100, "Chapter 5: Risk Controls", "Risk controls track audit trails and latency SLOs."),
        (115, "Chapter 6: Final Outlook", "Final outlook targets 99.9% instant answer recall."),
    ]
    for pno in range(1, 121):
        p = doc.new_page(width=595, height=842)
        chap_title = next((t for sp, t, _ in reversed(chapters) if pno >= sp), "Front Matter")
        chap_fact = next((f for sp, _, f in reversed(chapters) if pno >= sp), "Overview note.")
        p.insert_text((50, 60), chap_title, fontsize=13)
        p.insert_text((50, 95), f"Book page {pno}: {chap_fact} Benchmark ref BK-{pno:03d}.", fontsize=10)
    for sp, t, _ in chapters:
        toc_entries.append([1, t, sp])
    doc.set_toc(toc_entries)
    pdf_bytes = doc.tobytes()
    doc.close()

    idx_book = parse_document_bytes(pdf_bytes, "Big_120p_Book.pdf", doc_id="book120")
    assert idx_book.total_pages == 120
    assert len(idx_book.toc) == 6
    assert "Chapter 3: Table Pipelines" in idx_book.page_labels[50]

    notes_md = b"# Addendum Metrics\nCombined addendum notes confirm uptime 99.95% and Q4 savings $420k.\n"
    idx_notes = parse_document_bytes(notes_md, "addendum.md", doc_id="add1")

    retriever = HybridRetriever([idx_book, idx_notes])
    ctx = retriever.search(
        "Summarize the whole book across all chapters and combine with addendum",
        top_k=5,
        tables_first=False,
    )
    assert len(ctx.book_outline) == 2
    assert "Chapter 6: Final Outlook" in ctx.book_outline[0]
    assert "addendum.md" in ctx.book_outline[1]
    cited_pages = {c.page_number for c in ctx.citations if c.doc_id == "book120"}
    assert min(cited_pages) <= 5
    assert max(cited_pages) >= 100
    assert any(c.doc_id == "add1" for c in ctx.citations)

    reply = build_data_reply(ctx, "Summarize the whole book across chapters and combine addendum")
    assert "**Book / Document Structure**" in reply
    assert "Chapter 3: Table Pipelines" in reply

    msgs = build_messages("Summarize the whole book", retrieved=ctx)
    assert "Book / Document Structure:" in msgs[-1]["content"]

    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        r_up = client.post(
            "/api/documents/upload",
            files={"file": ("Big_120p_Book.pdf", io.BytesIO(pdf_bytes), "application/pdf")},
        )
        assert r_up.status_code == 200
        doc_id = r_up.json()["document"]["doc_id"]
        r_out = client.get(f"/api/documents/{doc_id}/outline")
        assert r_out.status_code == 200
        assert len(r_out.json()["toc"]) == 6


def test_large_table_beyond_row40_column_projection_and_borderless_table() -> None:
    # 1) 65-row CSV ledger: verify row 52 is indexed/retrieved and column projection works
    csv_lines = ["SKU,Region,Revenue,MarginPct"]
    for i in range(1, 66):
        csv_lines.append(f"SKU-{i:03d},Region-{(i % 4) + 1},{1000 + i * 25},{12.5 + (i % 10)}")
    idx_csv = parse_document_bytes("\n".join(csv_lines).encode("utf-8"), "ledger_65.csv", doc_id="csv65")

    retriever = HybridRetriever([idx_csv])
    ctx = retriever.search("Compare Revenue and MarginPct columns for SKU-052", top_k=4, tables_first=True)
    assert any("SKU-052" in c.snippet for c in ctx.citations)
    reply = build_data_reply(ctx, "Compare Revenue and MarginPct column stats for SKU-052")
    assert "SKU-052" in reply
    assert "MarginPct" in reply
    assert "Numeric summary" in reply

    # 2) Borderless whitespace-aligned table inside a PDF page (no drawn cell borders)
    doc = pymupdf.open()
    p = doc.new_page(width=595, height=842)
    p.insert_text((50, 60), "Regional Sales Summary", fontsize=13)
    rows = [
        ("Region", "Units", "Revenue", "Growth"),
        ("North", "1240", "$482,000", "14%"),
        ("South", "980", "$361,500", "9%"),
        ("East", "1410", "$519,200", "18%"),
        ("West", "1105", "$412,800", "11%"),
    ]
    xs = [50, 170, 270, 390]
    for r_idx, row in enumerate(rows):
        y = 105 + r_idx * 20
        for c_idx, val in enumerate(row):
            p.insert_text((xs[c_idx], y), val, fontsize=10)
    idx_bl = parse_document_bytes(doc.tobytes(), "borderless_tbl.pdf", doc_id="bl1")
    doc.close()

    assert len(idx_bl.tables) >= 1
    assert any(
        any("North" in " ".join(r) and "$482,000" in " ".join(r) for r in tbl.rows)
        for tbl in idx_bl.tables
    )
