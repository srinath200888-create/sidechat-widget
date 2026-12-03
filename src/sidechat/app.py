"""Production FastAPI server for SideChat PDF Studio & Embeddable Side-Widget."""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterator

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from sidechat.llm import (
    PROVIDER_PRESETS,
    build_offline_answer,
    check_server,
    create_client,
    load_lms_model,
    probe_lms,
    split_thinking,
    start_lms_server,
    stream_answer,
)
from sidechat.models import AppSettings, DocumentIndex, DocumentMeta
from sidechat.pdf_rag import (
    SUPPORTED_EXTENSIONS,
    HybridRetriever,
    all_tables_to_zip_bytes,
    compute_hash,
    load_index,
    parse_document_bytes,
    render_pdf_page_png,
    save_index,
    summarize_table,
    table_to_csv_bytes,
    table_to_json_bytes,
)
from sidechat.store import SideChatStore, default_data_dir

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#2563EB"/>'
    '<rect x="14" y="14" width="22" height="36" rx="4" fill="#FFFFFF" opacity="0.92"/>'
    '<rect x="40" y="14" width="12" height="36" rx="4" fill="#93C5FD"/>'
    "</svg>"
)


class SettingsUpdateRequest(BaseModel):
    active_mode: str | None = None
    provider_preset: str = "gemini"
    base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    api_key: str | None = None
    chat_model: str = ""
    top_k: int = Field(default=5, ge=2, le=15)
    temperature: float = Field(default=0.2, ge=0.0, le=1.0)


class ModeSwitchRequest(BaseModel):
    active_mode: str = Field(..., pattern="^(online|local|offline)$")


class LmsLoadRequest(BaseModel):
    model_key: str = Field(..., min_length=1)


class SessionCreateRequest(BaseModel):
    title: str = "New Chat"
    doc_ids: list[str] = Field(default_factory=list)


class SessionUpdateRequest(BaseModel):
    title: str | None = None
    doc_ids: list[str] | None = None


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1)
    session_id: str | None = None
    doc_ids: list[str] | None = None
    tables_first: bool = False


def _sse(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _apply_initial_env(store: SideChatStore) -> None:
    if store.has_saved_settings():
        return
    s = store.load_settings()
    if mode := os.getenv("SIDECHAT_MODE"):
        if mode in ("online", "local", "offline"):
            s.active_mode = mode
    if prov := os.getenv("SIDECHAT_PROVIDER"):
        if prov in PROVIDER_PRESETS:
            prof = s.online_profile if PROVIDER_PRESETS[prov]["mode"] == "online" else s.local_profile
            prof.provider_preset = prov
            prof.base_url = str(PROVIDER_PRESETS[prov]["base_url"])
    target = s.online_profile if s.active_mode == "online" else s.local_profile
    if url := os.getenv("SIDECHAT_BASE_URL"):
        target.base_url = url
    if key := os.getenv("SIDECHAT_API_KEY"):
        target.api_key = key
    if model := os.getenv("SIDECHAT_MODEL"):
        target.chat_model = model
    s.sync_active_profile()
    store.save_settings(s)


def _merge_settings(current: AppSettings, payload: SettingsUpdateRequest) -> AppSettings:
    preset_info = PROVIDER_PRESETS.get(payload.provider_preset, PROVIDER_PRESETS["custom"])
    mode = payload.active_mode or str(preset_info.get("mode", "online"))
    if mode not in ("online", "local", "offline"):
        mode = "online"

    updated = AppSettings.from_dict(current.to_dict(mask_key=False))
    updated.active_mode = mode
    updated.top_k = payload.top_k
    updated.temperature = payload.temperature

    if mode != "offline":
        prof = updated.online_profile if mode == "online" else updated.local_profile
        if payload.api_key is None or payload.api_key == "__KEEP__":
            resolved_key = prof.api_key
        else:
            resolved_key = payload.api_key.strip()
        prof.provider_preset = payload.provider_preset
        prof.base_url = payload.base_url.strip() or str(preset_info.get("base_url", prof.base_url))
        prof.api_key = resolved_key
        prof.chat_model = payload.chat_model.strip()

    updated.sync_active_profile()
    return updated


def create_app(data_dir: Path | None = None, widget_dir: Path | None = None) -> FastAPI:
    load_dotenv()
    resolved_data = data_dir or Path(os.getenv("SIDECHAT_DATA_DIR") or default_data_dir())
    uploads_dir = resolved_data / "uploads"
    indexes_dir = resolved_data / "indexes"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    indexes_dir.mkdir(parents=True, exist_ok=True)

    max_upload_mb = int(os.getenv("SIDECHAT_MAX_UPLOAD_MB", "50"))
    max_upload_bytes = max_upload_mb * 1024 * 1024
    cors_raw = os.getenv("SIDECHAT_CORS_ORIGINS", "*").strip()
    cors_origins = ["*"] if cors_raw == "*" else [o.strip() for o in cors_raw.split(",") if o.strip()]

    resolved_widget = widget_dir or (Path(__file__).resolve().parents[2] / "widget")
    store = SideChatStore(resolved_data / "sidechat.db")
    _apply_initial_env(store)

    index_cache: dict[str, DocumentIndex] = {}

    def _get_index(meta: DocumentMeta) -> DocumentIndex:
        if meta.doc_id in index_cache:
            return index_cache[meta.doc_id]
        p = Path(meta.index_path)
        if not p.exists():
            raise HTTPException(status_code=404, detail=f"Index missing for {meta.filename}")
        idx = load_index(p)
        index_cache[meta.doc_id] = idx
        return idx

    def _save_parsed_document(raw: bytes, fname: str) -> tuple[DocumentMeta, bool]:
        fhash = compute_hash(raw)
        existing = store.get_document_by_hash(fhash)
        if existing:
            return existing, True

        doc_id = uuid.uuid4().hex[:12]
        ext = Path(fname).suffix.lower()
        stem = _SAFE_NAME_RE.sub("_", Path(fname).stem)[:50] or "doc"
        stored_path = uploads_dir / f"{doc_id}_{stem}{ext}"
        stored_path.write_bytes(raw)

        try:
            idx = parse_document_bytes(raw, fname, doc_id=doc_id)
        except Exception as exc:
            stored_path.unlink(missing_ok=True)
            raise HTTPException(status_code=422, detail=f"Could not parse {fname}: {exc}") from exc

        index_path = indexes_dir / f"{doc_id}.json"
        save_index(idx, index_path)
        index_cache[doc_id] = idx

        meta = DocumentMeta(
            doc_id=doc_id,
            filename=fname,
            file_ext=ext,
            file_hash=fhash,
            file_size_bytes=len(raw),
            total_pages=idx.total_pages,
            chunk_count=len(idx.chunks),
            table_count=len(idx.tables),
            stored_path=str(stored_path),
            index_path=str(index_path),
            starter_questions=idx.starter_questions,
        )
        store.add_document(meta)
        return meta, False

    app = FastAPI(title="SideChat Studio", version="1.0.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.store = store

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return Response(content=_FAVICON_SVG, media_type="image/svg+xml")

    # ─── Health, Settings & LM Studio ─────────────────────────────────────────

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        s = store.load_settings()
        return {
            "ok": True,
            "version": "1.0.0",
            "llm": asdict(check_server(s, timeout=1.5)),
            "lms": asdict(probe_lms()),
            "settings": s.to_dict(mask_key=True),
            "presets": PROVIDER_PRESETS,
            "documents": [d.to_dict() for d in store.list_documents()],
            "sessions": [sess.to_dict() for sess in store.list_sessions()],
        }

    @app.put("/api/settings")
    def update_settings(payload: SettingsUpdateRequest) -> dict[str, Any]:
        updated = _merge_settings(store.load_settings(), payload)
        store.save_settings(updated)
        return {
            "settings": updated.to_dict(mask_key=True),
            "llm": asdict(check_server(updated, timeout=2.5)),
            "lms": asdict(probe_lms()),
        }

    @app.post("/api/settings/test")
    def test_settings(payload: SettingsUpdateRequest) -> dict[str, Any]:
        probe = _merge_settings(store.load_settings(), payload)
        return {
            "llm": asdict(check_server(probe, timeout=3.5)),
            "lms": asdict(probe_lms()),
        }

    @app.post("/api/mode")
    def switch_mode(payload: ModeSwitchRequest) -> dict[str, Any]:
        s = store.load_settings()
        s.active_mode = payload.active_mode
        s.sync_active_profile()
        store.save_settings(s)
        return {
            "settings": s.to_dict(mask_key=True),
            "llm": asdict(check_server(s, timeout=2.5)),
            "lms": asdict(probe_lms()),
        }

    @app.post("/api/lmstudio/start")
    def api_start_lms() -> dict[str, Any]:
        ok, msg = start_lms_server()
        s = store.load_settings()
        s.active_mode = "local"
        s.local_profile.provider_preset = "lmstudio"
        s.local_profile.base_url = str(PROVIDER_PRESETS["lmstudio"]["base_url"])
        s.sync_active_profile()
        store.save_settings(s)
        return {
            "started": ok,
            "message": msg,
            "lms": asdict(probe_lms()),
            "llm": asdict(check_server(s, timeout=2.5)),
            "settings": s.to_dict(mask_key=True),
        }

    @app.post("/api/lmstudio/load")
    def api_load_lms(payload: LmsLoadRequest) -> dict[str, Any]:
        ok, msg = load_lms_model(payload.model_key)
        s = store.load_settings()
        if ok:
            s.active_mode = "local"
            s.local_profile.provider_preset = "lmstudio"
            s.local_profile.chat_model = payload.model_key.strip()
            s.sync_active_profile()
            store.save_settings(s)
        return {
            "loaded": ok,
            "message": msg,
            "lms": asdict(probe_lms()),
            "llm": asdict(check_server(s, timeout=2.5)),
            "settings": s.to_dict(mask_key=True),
        }

    # ─── Documents, Outline, Search, Pages & Tables ───────────────────────────

    @app.get("/api/documents")
    def list_documents() -> dict[str, Any]:
        return {
            "documents": [d.to_dict() for d in store.list_documents()],
            "supported": sorted(SUPPORTED_EXTENSIONS),
            "max_upload_mb": max_upload_mb,
        }

    @app.post("/api/documents/upload")
    async def upload_document(file: UploadFile = File(...)) -> dict[str, Any]:
        fname = Path(file.filename or "document.pdf").name
        ext = Path(fname).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file '{ext}'. Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}",
            )

        raw = await file.read()
        if not raw:
            raise HTTPException(status_code=400, detail="File is empty.")
        if len(raw) > max_upload_bytes:
            raise HTTPException(status_code=413, detail=f"File exceeds {max_upload_mb} MB limit.")

        meta, existed = _save_parsed_document(raw, fname)
        return {"document": meta.to_dict(), "already_existed": existed}

    @app.post("/api/documents/load-sample")
    def load_sample_pdf() -> dict[str, Any]:
        sample_path = Path(__file__).resolve().parents[2] / "sample_docs" / "Northstar_2026_Operations_Report.pdf"
        if not sample_path.exists():
            raise HTTPException(status_code=404, detail="Sample PDF not found")
        meta, existed = _save_parsed_document(sample_path.read_bytes(), sample_path.name)
        return {"document": meta.to_dict(), "already_existed": existed}

    @app.delete("/api/documents/{doc_id}")
    def delete_document(doc_id: str) -> dict[str, Any]:
        removed = store.delete_document(doc_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Document not found")
        index_cache.pop(doc_id, None)
        Path(removed.stored_path).unlink(missing_ok=True)
        Path(removed.index_path).unlink(missing_ok=True)
        return {"deleted": doc_id}

    @app.get("/api/documents/{doc_id}/outline")
    def get_document_outline(doc_id: str) -> dict[str, Any]:
        meta = store.get_document(doc_id)
        if not meta:
            raise HTTPException(status_code=404, detail="Document not found")
        idx = _get_index(meta)
        tbl_counts: dict[int, int] = {}
        for t in idx.tables:
            tbl_counts[t.page_number] = tbl_counts.get(t.page_number, 0) + 1

        total_words = 0
        outline: list[dict[str, Any]] = []
        for p in range(1, max(idx.total_pages, 1) + 1):
            txt = idx.page_texts.get(p, "")
            words = len(txt.split())
            total_words += words
            preview = next((ln.strip() for ln in txt.splitlines() if ln.strip()), "")[:95]
            outline.append(
                {
                    "page_number": p,
                    "section_label": idx.page_labels.get(p, f"Page {p}"),
                    "word_count": words,
                    "table_count": tbl_counts.get(p, 0),
                    "preview": preview,
                }
            )
        return {
            "doc_id": doc_id,
            "filename": idx.filename,
            "total_pages": idx.total_pages,
            "total_words": total_words,
            "table_count": len(idx.tables),
            "outline": outline,
        }

    @app.get("/api/documents/{doc_id}/search")
    def search_document(doc_id: str, q: str = Query(..., min_length=1)) -> dict[str, Any]:
        meta = store.get_document(doc_id)
        if not meta:
            raise HTTPException(status_code=404, detail="Document not found")
        idx = _get_index(meta)
        needle = q.strip().lower()
        hits: list[dict[str, Any]] = []
        for p in range(1, max(idx.total_pages, 1) + 1):
            txt = idx.page_texts.get(p, "")
            low = txt.lower()
            cnt = low.count(needle)
            if cnt > 0:
                pos = low.find(needle)
                start = max(0, pos - 60)
                end = min(len(txt), pos + len(needle) + 120)
                excerpt = ("..." if start > 0 else "") + txt[start:end].replace("\n", " ") + ("..." if end < len(txt) else "")
                hits.append(
                    {
                        "page_number": p,
                        "section_label": idx.page_labels.get(p, f"Page {p}"),
                        "match_count": cnt,
                        "excerpt": excerpt,
                    }
                )
        return {"doc_id": doc_id, "query": q, "hits": hits}

    @app.get("/api/documents/{doc_id}/pages/{page_number}")
    def get_page(doc_id: str, page_number: int) -> dict[str, Any]:
        meta = store.get_document(doc_id)
        if not meta:
            raise HTTPException(status_code=404, detail="Document not found")
        idx = _get_index(meta)
        if page_number < 1 or page_number > max(idx.total_pages, 1):
            raise HTTPException(status_code=404, detail="Page out of range")
        return {
            "doc_id": doc_id,
            "filename": idx.filename,
            "file_ext": idx.file_ext,
            "page_number": page_number,
            "total_pages": idx.total_pages,
            "section_label": idx.page_labels.get(page_number, f"Page {page_number}"),
            "text": idx.page_texts.get(page_number, ""),
            "has_image": idx.file_ext == ".pdf",
            "image_path": f"/api/documents/{doc_id}/pages/{page_number}/image" if idx.file_ext == ".pdf" else None,
        }

    @app.get("/api/documents/{doc_id}/pages/{page_number}/image")
    def get_page_image(
        doc_id: str,
        page_number: int,
        dpi: int = Query(default=155, ge=72, le=220),
    ) -> Response:
        meta = store.get_document(doc_id)
        if not meta or meta.file_ext != ".pdf":
            raise HTTPException(status_code=404, detail="PDF not found")
        try:
            png = render_pdf_page_png(Path(meta.stored_path), page_number, dpi=dpi)
        except IndexError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/api/documents/{doc_id}/tables")
    def list_tables(doc_id: str) -> dict[str, Any]:
        meta = store.get_document(doc_id)
        if not meta:
            raise HTTPException(status_code=404, detail="Document not found")
        idx = _get_index(meta)
        return {
            "doc_id": doc_id,
            "filename": idx.filename,
            "tables": [{**t.to_dict(), "summary": summarize_table(t)} for t in idx.tables],
        }

    @app.get("/api/documents/{doc_id}/tables/export-zip")
    def export_tables_zip(doc_id: str) -> Response:
        meta = store.get_document(doc_id)
        if not meta:
            raise HTTPException(status_code=404, detail="Document not found")
        idx = _get_index(meta)
        if not idx.tables:
            raise HTTPException(status_code=404, detail="No tables found")
        stem = Path(idx.filename).stem
        return Response(
            content=all_tables_to_zip_bytes(idx.filename, idx.tables),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{stem}_tables.zip"'},
        )

    @app.get("/api/documents/{doc_id}/tables/{table_id}/export")
    def export_table(
        doc_id: str,
        table_id: str,
        format: str = Query(default="csv", pattern="^(csv|json)$"),
    ) -> Response:
        meta = store.get_document(doc_id)
        if not meta:
            raise HTTPException(status_code=404, detail="Document not found")
        idx = _get_index(meta)
        tbl = next((t for t in idx.tables if t.table_id == table_id), None)
        if not tbl:
            raise HTTPException(status_code=404, detail="Table not found")
        if format == "json":
            return Response(
                content=table_to_json_bytes(tbl),
                media_type="application/json",
                headers={"Content-Disposition": f'attachment; filename="{table_id}.json"'},
            )
        return Response(
            content=table_to_csv_bytes(tbl),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{table_id}.csv"'},
        )

    # ─── Multi-Session Threads, Export & Streaming Chat ───────────────────────

    @app.get("/api/sessions")
    def list_sessions() -> dict[str, Any]:
        return {"sessions": [s.to_dict() for s in store.list_sessions()]}

    @app.post("/api/sessions")
    def create_session(payload: SessionCreateRequest) -> dict[str, Any]:
        sess = store.create_session(title=payload.title, doc_ids=payload.doc_ids)
        return {"session": sess.to_dict()}

    @app.get("/api/sessions/{session_id}")
    def get_session_messages(session_id: str) -> dict[str, Any]:
        sess = store.get_session(session_id)
        if not sess:
            return {"session": None, "session_id": session_id, "messages": []}
        return {
            "session": sess.to_dict(),
            "session_id": session_id,
            "messages": [m.to_dict() for m in store.get_messages(session_id)],
        }

    @app.patch("/api/sessions/{session_id}")
    def patch_session(session_id: str, payload: SessionUpdateRequest) -> dict[str, Any]:
        if not store.session_exists(session_id):
            raise HTTPException(status_code=404, detail="Session not found")
        store.update_session(session_id, title=payload.title, doc_ids=payload.doc_ids)
        return {"session": store.get_session(session_id).to_dict()}  # type: ignore[union-attr]

    @app.delete("/api/sessions/{session_id}")
    def delete_session(session_id: str) -> dict[str, Any]:
        store.delete_session(session_id)
        return {"deleted": session_id}

    @app.get("/api/sessions/{session_id}/export")
    def export_session_markdown(session_id: str) -> Response:
        sess = store.get_session(session_id)
        if not sess:
            raise HTTPException(status_code=404, detail="Session not found")
        msgs = store.get_messages(session_id)
        lines = [f"# {sess.title}\n"]
        for m in msgs:
            role = "You" if m.role == "user" else f"SideChat ({m.mode})"
            lines.append(f"## {role}\n\n{m.content}\n")
            if m.citations:
                cites = ", ".join(
                    f"[Source {c['source_num']}] {c['filename']} ({c['section_label']})"
                    for c in m.citations
                )
                lines.append(f"*Sources: {cites}*\n")
            lines.append("---\n")
        safe = _SAFE_NAME_RE.sub("_", sess.title)[:40] or "chat"
        return Response(
            content="\n".join(lines).encode("utf-8"),
            media_type="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="{safe}.md"'},
        )

    @app.post("/api/chat")
    def chat(payload: ChatRequest) -> StreamingResponse:
        query = payload.message.strip()
        if not query:
            raise HTTPException(status_code=400, detail="Message cannot be empty.")

        all_docs = store.list_documents()
        if payload.doc_ids is None:
            active_docs = all_docs
        else:
            allowed = set(payload.doc_ids)
            active_docs = [d for d in all_docs if d.doc_id in allowed]
        selected_ids = [d.doc_id for d in active_docs]

        sess = store.get_session(payload.session_id) if payload.session_id else None
        if sess:
            sid = sess.id
            if sess.message_count == 0 and sess.title == "New Chat":
                store.update_session(sid, title=query[:60], doc_ids=selected_ids)
            elif payload.doc_ids is not None:
                store.update_session(sid, doc_ids=selected_ids)
        else:
            sid = store.create_session(query[:60], doc_ids=selected_ids).id

        history = [
            {"role": m.role, "content": m.content}
            for m in store.get_messages(sid)
            if m.role in ("user", "assistant")
        ]
        store.add_message(sid, "user", query)

        settings = store.load_settings()
        status = check_server(settings, timeout=2.0)
        indexes = [_get_index(d) for d in active_docs]
        doc_names = [d.filename for d in active_docs]

        retrieved = (
            HybridRetriever(indexes).search(query, top_k=settings.top_k, tables_first=payload.tables_first)
            if indexes
            else None
        )
        citations = [c.to_dict() for c in retrieved.citations] if retrieved else []
        model = settings.chat_model or (status.models[0] if status.models else "")
        use_llm = settings.active_mode != "offline" and bool(status.online and model)

        def _stream() -> Iterator[str]:
            mode = settings.active_mode if use_llm else "offline"
            yield _sse(
                "meta",
                {
                    "session_id": sid,
                    "mode": mode,
                    "model": model if use_llm else "Offline Search",
                    "citations": citations,
                },
            )

            if not use_llm:
                offline = build_offline_answer(retrieved, query, doc_names=doc_names)
                if settings.active_mode != "offline" and status.error:
                    offline = f"> **{settings.provider_preset} Notice:** {status.error}\n\n{offline}"
                yield _sse("token", {"text": offline})
                saved = store.add_message(sid, "assistant", offline, citations=citations, mode="offline")
                yield _sse("done", {"session_id": sid, "message": saved.to_dict()})
                return

            client = create_client(settings.base_url, settings.api_key)
            chunks: list[str] = []
            try:
                for piece in stream_answer(
                    client,
                    model,
                    query,
                    retrieved=retrieved,
                    history=history,
                    doc_names=doc_names,
                    temperature=settings.temperature,
                ):
                    chunks.append(piece)
                    yield _sse("token", {"text": piece})
            except Exception as exc:
                fallback = build_offline_answer(retrieved, query, doc_names=doc_names)
                err_txt = f"> **LLM Notice ({model}):** {exc}\n\n---\n\n{fallback}"
                yield _sse("token", {"text": err_txt})
                saved = store.add_message(sid, "assistant", err_txt, citations=citations, mode="offline")
                yield _sse("done", {"session_id": sid, "message": saved.to_dict()})
                return

            full = "".join(chunks)
            thinking, visible = split_thinking(full)
            saved = store.add_message(
                sid,
                "assistant",
                visible or full,
                thinking=thinking,
                citations=citations,
                mode=settings.active_mode,
            )
            yield _sse("done", {"session_id": sid, "message": saved.to_dict()})

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ─── Embeddable Widget JS & Full Center Document Studio ───────────────────

    @app.get("/widget.js")
    def serve_widget_js() -> Response:
        js_path = resolved_widget / "widget.js"
        return Response(
            content=js_path.read_text(encoding="utf-8"),
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/")
    def serve_studio() -> FileResponse:
        index_file = resolved_widget / "index.html"
        if not index_file.exists():
            index_file = resolved_widget / "demo.html"
        return FileResponse(index_file)

    return app


app = create_app()
