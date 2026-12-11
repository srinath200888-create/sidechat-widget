"""Production FastAPI server for SideChat Studio: Dual DB (SQLite FTS5 / PostgreSQL), RAM caches, central admin isolation & SSE RAG."""

from __future__ import annotations

import hmac
import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterator

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from sidechat.cache import MemoryCache, RateLimiter
from sidechat.llm import (
    PROVIDER_PRESETS,
    ServerStatus,
    build_data_reply,
    check_server,
    create_client,
    load_lms_model,
    normalize_base_url,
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
    parse_document_bytes,
    render_pdf_bytes_png,
    render_pdf_page_png,
    summarize_table,
    table_to_csv_bytes,
    table_to_json_bytes,
)
from sidechat.store import SideChatStore, default_data_dir

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_SAFE_CLIENT_RE = re.compile(r"^[a-zA-Z0-9._:-]{1,64}$")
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
    data_only: bool = False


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
        prof.base_url = normalize_base_url(
            payload.base_url.strip() or str(preset_info.get("base_url", prof.base_url)),
            payload.provider_preset,
        )
        prof.api_key = resolved_key
        prof.chat_model = payload.chat_model.strip()

    updated.sync_active_profile()
    return updated


def create_app(
    data_dir: Path | None = None,
    widget_dir: Path | None = None,
    database_url: str | None = None,
) -> FastAPI:
    load_dotenv()
    resolved_data = data_dir or Path(os.getenv("SIDECHAT_DATA_DIR") or default_data_dir())
    uploads_dir = resolved_data / "uploads"
    indexes_dir = resolved_data / "indexes"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    indexes_dir.mkdir(parents=True, exist_ok=True)

    max_upload_mb = int(os.getenv("SIDECHAT_MAX_UPLOAD_MB", "250"))
    max_upload_bytes = max_upload_mb * 1024 * 1024
    cors_raw = os.getenv("SIDECHAT_CORS_ORIGINS", "*").strip()
    cors_origins = ["*"] if cors_raw == "*" else [o.strip() for o in cors_raw.split(",") if o.strip()]

    admin_key = os.getenv("SIDECHAT_ADMIN_KEY", "").strip()
    central_mode = bool(admin_key)
    allow_public_uploads = os.getenv("SIDECHAT_ALLOW_PUBLIC_UPLOADS", "").strip().lower() in ("1", "true", "yes")
    rate_limit_rpm = int(os.getenv("SIDECHAT_RATE_LIMIT_RPM", "120"))
    upload_limit_rpm = int(os.getenv("SIDECHAT_UPLOAD_RATE_LIMIT_RPM", "30"))

    resolved_widget = widget_dir or (Path(__file__).resolve().parents[2] / "widget")
    store = SideChatStore(resolved_data / "sidechat.db", database_url=database_url)
    _apply_initial_env(store)

    index_cache: MemoryCache[str, DocumentIndex] = MemoryCache(max_items=128)
    retriever_cache: MemoryCache[tuple[str, ...], HybridRetriever] = MemoryCache(max_items=64, ttl_seconds=1800)
    answer_cache: MemoryCache[tuple[Any, ...], dict[str, Any]] = MemoryCache(max_items=1024, ttl_seconds=600)
    png_cache: MemoryCache[tuple[str, int, int], bytes] = MemoryCache(max_items=160)
    outline_cache: MemoryCache[str, dict[str, Any]] = MemoryCache(max_items=128)

    chat_limiter = RateLimiter(rpm=rate_limit_rpm)
    upload_limiter = RateLimiter(rpm=upload_limit_rpm)

    # ─── Access, Isolation, Caching & DB Blob Helpers ─────────────────────────

    def _client_ip(request: Request) -> str:
        fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        return fwd or (request.client.host if request.client else "local")

    def _resolve_client_id(request: Request) -> str:
        hdr = (request.headers.get("x-sidechat-client") or "").strip()
        if hdr and _SAFE_CLIENT_RE.match(hdr):
            return hdr
        if central_mode:
            digest = hashlib.sha256(_client_ip(request).encode("utf-8")).hexdigest()[:12]
            return f"ip-{digest}"
        return "default"

    def _is_admin(request: Request) -> bool:
        if not admin_key:
            return True
        supplied = (request.headers.get("x-admin-key") or "").strip()
        if not supplied:
            auth = (request.headers.get("authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
        return bool(supplied) and hmac.compare_digest(supplied, admin_key)

    def _require_admin(request: Request) -> None:
        if not _is_admin(request):
            raise HTTPException(
                status_code=403,
                detail="Admin key required on this central server. Unlock Admin in SideChat Settings.",
            )

    def _check_limit(limiter: RateLimiter, request: Request) -> None:
        key = f"{_client_ip(request)}:{_resolve_client_id(request)}"
        ok, retry = limiter.allow(key)
        if not ok:
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please wait briefly before retrying.",
                headers={"Retry-After": str(retry)},
            )

    def _can_read_doc(meta: DocumentMeta, request: Request) -> bool:
        if meta.owner_id == "public" or _is_admin(request):
            return True
        return meta.owner_id == f"client:{_resolve_client_id(request)}"

    def _get_doc_for_request(doc_id: str, request: Request) -> DocumentMeta:
        meta = store.get_document(doc_id)
        if not meta or not _can_read_doc(meta, request):
            raise HTTPException(status_code=404, detail="Document not found")
        return meta

    def _visible_docs(request: Request) -> list[DocumentMeta]:
        if _is_admin(request):
            return store.list_documents()
        return store.list_documents(client_id=_resolve_client_id(request))

    def _get_index(meta: DocumentMeta) -> DocumentIndex:
        cache_key = f"{meta.doc_id}:{meta.file_hash}"
        if cached := index_cache.get(cache_key):
            return cached
        p = Path(meta.index_path)
        if p.exists():
            idx = DocumentIndex.from_dict(json.loads(p.read_text(encoding="utf-8")))
            return index_cache.set(cache_key, idx)
        if raw_json := store.get_document_index_json(meta.doc_id):
            idx = DocumentIndex.from_dict(json.loads(raw_json))
            return index_cache.set(cache_key, idx)
        raise HTTPException(status_code=404, detail=f"Index missing for {meta.filename}")

    def _get_retriever(docs: list[DocumentMeta]) -> HybridRetriever:
        key = tuple(sorted(f"{d.doc_id}:{d.file_hash}" for d in docs))
        if cached := retriever_cache.get(key):
            return cached
        indexes = [_get_index(d) for d in docs]
        return retriever_cache.set(key, HybridRetriever(indexes))

    def _invalidate_doc_caches(doc_id: str | None = None) -> None:
        answer_cache.invalidate()
        retriever_cache.invalidate()
        if doc_id:
            index_cache.invalidate(lambda k: k.startswith(f"{doc_id}:"))
            png_cache.invalidate(lambda k: k[0].startswith(f"{doc_id}:"))
            outline_cache.invalidate(lambda k: k.startswith(f"{doc_id}:"))

    def _save_parsed_document(raw: bytes, fname: str, *, owner_id: str = "public") -> tuple[DocumentMeta, bool]:
        fhash = compute_hash(raw)
        existing = store.get_document_by_hash(fhash, owner_id=owner_id)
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

        index_json = json.dumps(idx.to_dict(), ensure_ascii=False)
        index_path = indexes_dir / f"{doc_id}.json"
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_path.write_text(index_json, encoding="utf-8")
        index_cache.set(f"{doc_id}:{fhash}", idx)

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
            owner_id=owner_id,
        )
        blob_bytes = raw if (store.is_postgres or len(raw) <= 25 * 1024 * 1024) else None
        store.add_document(meta, index_json=index_json, raw_bytes=blob_bytes, chunks=idx.chunks)
        _invalidate_doc_caches()
        return meta, False

    def _safe_settings_view(s: AppSettings, is_admin: bool) -> dict[str, Any]:
        full = s.to_dict(mask_key=True)
        if not central_mode or is_admin:
            return full
        return {
            "active_mode": full["active_mode"],
            "provider_preset": full["provider_preset"],
            "chat_model": full["chat_model"],
            "top_k": full["top_k"],
            "temperature": full["temperature"],
            "has_api_key": full["has_api_key"],
        }

    # ─── FastAPI App & Middleware ─────────────────────────────────────────────

    app = FastAPI(title="SideChat Studio", version="1.1.0")
    app.add_middleware(GZipMiddleware, minimum_size=512)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Response-Time-Ms", "Retry-After"],
    )
    app.state.store = store

    @app.middleware("http")
    async def add_timing_header(request: Request, call_next):  # type: ignore[no-untyped-def]
        t0 = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        response.headers["X-Response-Time-Ms"] = f"{elapsed_ms:.2f}"
        return response

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return Response(content=_FAVICON_SVG, media_type="image/svg+xml")

    # ─── Health, Settings & LM Studio ─────────────────────────────────────────

    @app.get("/api/health")
    def health(request: Request) -> dict[str, Any]:
        s = store.load_settings()
        is_adm = _is_admin(request)
        cid = _resolve_client_id(request)
        llm_status = asdict(check_server(s, timeout=1.5))
        if central_mode and not is_adm:
            llm_status = {"online": llm_status["online"], "provider_preset": llm_status["provider_preset"], "models": []}
        return {
            "ok": True,
            "version": "1.1.0",
            "db_backend": store.backend_name,
            "central_mode": central_mode,
            "is_admin": is_adm,
            "allow_public_uploads": allow_public_uploads,
            "rate_limit_rpm": rate_limit_rpm,
            "llm": llm_status,
            "lms": asdict(probe_lms()) if (not central_mode or is_adm) else {"cli_available": False, "server_running": False, "downloaded_models": [], "loaded_models": []},
            "settings": _safe_settings_view(s, is_adm),
            "presets": PROVIDER_PRESETS if (not central_mode or is_adm) else {},
            "documents": [d.to_dict() for d in _visible_docs(request)],
            "sessions": [sess.to_dict() for sess in store.list_sessions(client_id=cid)],
            "cache": {
                "retriever": retriever_cache.stats(),
                "answers": answer_cache.stats(),
                "pages": png_cache.stats(),
            },
        }

    @app.post("/api/admin/verify")
    def verify_admin(request: Request) -> dict[str, Any]:
        _require_admin(request)
        return {"ok": True, "is_admin": True}

    @app.put("/api/settings")
    def update_settings(payload: SettingsUpdateRequest, request: Request) -> dict[str, Any]:
        _require_admin(request)
        updated = _merge_settings(store.load_settings(), payload)
        store.save_settings(updated)
        answer_cache.invalidate()
        return {
            "settings": updated.to_dict(mask_key=True),
            "llm": asdict(check_server(updated, timeout=2.5)),
            "lms": asdict(probe_lms()),
        }

    @app.post("/api/settings/test")
    def test_settings(payload: SettingsUpdateRequest, request: Request) -> dict[str, Any]:
        _require_admin(request)
        probe = _merge_settings(store.load_settings(), payload)
        return {
            "llm": asdict(check_server(probe, timeout=3.5)),
            "lms": asdict(probe_lms()),
        }

    @app.post("/api/mode")
    def switch_mode(payload: ModeSwitchRequest, request: Request) -> dict[str, Any]:
        _require_admin(request)
        s = store.load_settings()
        s.active_mode = payload.active_mode
        s.sync_active_profile()
        store.save_settings(s)
        answer_cache.invalidate()
        return {
            "settings": s.to_dict(mask_key=True),
            "llm": asdict(check_server(s, timeout=2.5)),
            "lms": asdict(probe_lms()),
        }

    @app.post("/api/lmstudio/start")
    def api_start_lms(request: Request) -> dict[str, Any]:
        _require_admin(request)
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
    def api_load_lms(payload: LmsLoadRequest, request: Request) -> dict[str, Any]:
        _require_admin(request)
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

    # ─── Documents, Outline, FTS5 Search, Pages & Tables ──────────────────────

    @app.get("/api/documents")
    def list_documents(request: Request) -> dict[str, Any]:
        return {
            "documents": [d.to_dict() for d in _visible_docs(request)],
            "supported": sorted(SUPPORTED_EXTENSIONS),
            "max_upload_mb": max_upload_mb,
        }

    @app.post("/api/documents/upload")
    async def upload_document(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
        _check_limit(upload_limiter, request)
        is_adm = _is_admin(request)
        if central_mode and not is_adm and not allow_public_uploads:
            raise HTTPException(status_code=403, detail="Uploads are restricted to admins on this central server.")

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

        owner_id = "public" if is_adm else f"client:{_resolve_client_id(request)}"
        meta, existed = _save_parsed_document(raw, fname, owner_id=owner_id)
        return {"document": meta.to_dict(), "already_existed": existed}

    @app.post("/api/documents/load-sample")
    def load_sample_pdf(request: Request) -> dict[str, Any]:
        _require_admin(request)
        sample_path = Path(__file__).resolve().parents[2] / "sample_docs" / "Northstar_2026_Operations_Report.pdf"
        if not sample_path.exists():
            raise HTTPException(status_code=404, detail="Sample PDF not found")
        meta, existed = _save_parsed_document(sample_path.read_bytes(), sample_path.name, owner_id="public")
        return {"document": meta.to_dict(), "already_existed": existed}

    @app.delete("/api/documents/{doc_id}")
    def delete_document(doc_id: str, request: Request) -> dict[str, Any]:
        meta = _get_doc_for_request(doc_id, request)
        if not _is_admin(request) and meta.owner_id != f"client:{_resolve_client_id(request)}":
            raise HTTPException(status_code=403, detail="Only admins can delete shared knowledge-base documents.")
        removed = store.delete_document(doc_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Document not found")
        _invalidate_doc_caches(doc_id)
        Path(removed.stored_path).unlink(missing_ok=True)
        Path(removed.index_path).unlink(missing_ok=True)
        return {"deleted": doc_id}

    @app.get("/api/documents/{doc_id}/outline")
    def get_document_outline(doc_id: str, request: Request) -> dict[str, Any]:
        meta = _get_doc_for_request(doc_id, request)
        cache_key = f"{meta.doc_id}:{meta.file_hash}"
        if cached := outline_cache.get(cache_key):
            return cached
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
        payload = {
            "doc_id": doc_id,
            "filename": idx.filename,
            "total_pages": idx.total_pages,
            "total_words": total_words,
            "table_count": len(idx.tables),
            "toc": idx.toc,
            "outline": outline,
        }
        return outline_cache.set(cache_key, payload)

    @app.get("/api/documents/{doc_id}/search")
    def search_document(doc_id: str, request: Request, q: str = Query(..., min_length=1)) -> dict[str, Any]:
        meta = _get_doc_for_request(doc_id, request)
        idx = _get_index(meta)
        needle = q.strip().lower()
        hits: list[dict[str, Any]] = []

        # Fast path: use DB full-text search to narrow candidate pages first when available
        fts_rows = store.search_chunks_fts(doc_id, q, limit=15)
        candidate_pages: list[int] = []
        if fts_rows:
            seen_p: set[int] = set()
            for r in fts_rows:
                p = int(r["page_number"])
                if p not in seen_p:
                    seen_p.add(p)
                    candidate_pages.append(p)

        pages_to_scan = candidate_pages or list(range(1, max(idx.total_pages, 1) + 1))
        for p in pages_to_scan:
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
        if not hits and candidate_pages:
            # Exact substring fallback across all pages if FTS tokenizer skipped symbols/hyphenations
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
    def get_page(doc_id: str, page_number: int, request: Request) -> dict[str, Any]:
        meta = _get_doc_for_request(doc_id, request)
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
        request: Request,
        dpi: int = Query(default=155, ge=72, le=220),
    ) -> Response:
        meta = _get_doc_for_request(doc_id, request)
        if meta.file_ext != ".pdf":
            raise HTTPException(status_code=404, detail="PDF not found")
        cache_key = (f"{meta.doc_id}:{meta.file_hash}", page_number, dpi)
        png = png_cache.get(cache_key)
        if png is None:
            try:
                p = Path(meta.stored_path)
                if p.exists():
                    png = render_pdf_page_png(p, page_number, dpi=dpi)
                elif raw := store.get_document_raw_bytes(doc_id):
                    png = render_pdf_bytes_png(raw, page_number, dpi=dpi)
                else:
                    raise HTTPException(status_code=404, detail="PDF binary not found")
            except IndexError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            png_cache.set(cache_key, png)
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/api/documents/{doc_id}/tables")
    def list_tables(doc_id: str, request: Request) -> dict[str, Any]:
        meta = _get_doc_for_request(doc_id, request)
        idx = _get_index(meta)
        return {
            "doc_id": doc_id,
            "filename": idx.filename,
            "tables": [{**t.to_dict(), "summary": summarize_table(t)} for t in idx.tables],
        }

    @app.get("/api/documents/{doc_id}/tables/export-zip")
    def export_tables_zip(doc_id: str, request: Request) -> Response:
        meta = _get_doc_for_request(doc_id, request)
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
        request: Request,
        format: str = Query(default="csv", pattern="^(csv|json)$"),
    ) -> Response:
        meta = _get_doc_for_request(doc_id, request)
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

    # ─── Multi-Session Threads (Per-Client Isolated), Export & Cached Chat ───

    @app.get("/api/sessions")
    def list_sessions(request: Request) -> dict[str, Any]:
        cid = _resolve_client_id(request)
        return {"sessions": [s.to_dict() for s in store.list_sessions(client_id=cid)]}

    @app.post("/api/sessions")
    def create_session(payload: SessionCreateRequest, request: Request) -> dict[str, Any]:
        cid = _resolve_client_id(request)
        sess = store.create_session(title=payload.title, doc_ids=payload.doc_ids, client_id=cid)
        return {"session": sess.to_dict()}

    @app.get("/api/sessions/{session_id}")
    def get_session_messages(session_id: str, request: Request) -> dict[str, Any]:
        cid = _resolve_client_id(request)
        sess = store.get_session(session_id, client_id=cid)
        if not sess:
            return {"session": None, "session_id": session_id, "messages": []}
        return {
            "session": sess.to_dict(),
            "session_id": session_id,
            "messages": [m.to_dict() for m in store.get_messages(session_id)],
        }

    @app.patch("/api/sessions/{session_id}")
    def patch_session(session_id: str, payload: SessionUpdateRequest, request: Request) -> dict[str, Any]:
        cid = _resolve_client_id(request)
        if not store.session_exists(session_id, client_id=cid):
            raise HTTPException(status_code=404, detail="Session not found")
        store.update_session(session_id, title=payload.title, doc_ids=payload.doc_ids, client_id=cid)
        return {"session": store.get_session(session_id, client_id=cid).to_dict()}  # type: ignore[union-attr]

    @app.delete("/api/sessions/{session_id}")
    def delete_session(session_id: str, request: Request) -> dict[str, Any]:
        cid = _resolve_client_id(request)
        if not store.session_exists(session_id, client_id=cid):
            raise HTTPException(status_code=404, detail="Session not found")
        store.delete_session(session_id, client_id=cid)
        return {"deleted": session_id}

    @app.get("/api/sessions/{session_id}/export")
    def export_session_markdown(session_id: str, request: Request) -> Response:
        cid = _resolve_client_id(request)
        sess = store.get_session(session_id, client_id=cid)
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
    def chat(payload: ChatRequest, request: Request) -> StreamingResponse:
        _check_limit(chat_limiter, request)
        query = payload.message.strip()
        if not query:
            raise HTTPException(status_code=400, detail="Message cannot be empty.")

        cid = _resolve_client_id(request)
        all_visible = _visible_docs(request)
        if payload.doc_ids is None:
            active_docs = all_visible
        else:
            allowed = set(payload.doc_ids)
            active_docs = [d for d in all_visible if d.doc_id in allowed]
        selected_ids = [d.doc_id for d in active_docs]

        sess = store.get_session(payload.session_id, client_id=cid) if payload.session_id else None
        if sess:
            sid = sess.id
            if sess.message_count == 0 and sess.title == "New Chat":
                store.update_session(sid, title=query[:60], doc_ids=selected_ids, client_id=cid)
            elif payload.doc_ids is not None:
                store.update_session(sid, doc_ids=selected_ids, client_id=cid)
        else:
            sid = store.create_session(query[:60], doc_ids=selected_ids, client_id=cid).id

        history = [
            {"role": m.role, "content": m.content}
            for m in store.get_messages(sid)
            if m.role in ("user", "assistant")
        ]
        store.add_message(sid, "user", query)

        settings = store.load_settings()
        doc_names = [d.filename for d in active_docs]
        zero_text_docs = bool(active_docs) and all(d.chunk_count == 0 for d in active_docs)
        doc_sig = tuple(sorted(f"{d.doc_id}:{d.file_hash}" for d in active_docs))

        if payload.data_only or settings.active_mode == "offline":
            status = ServerStatus(online=False, provider_preset=settings.active_mode, models=[])
            model = ""
            use_llm = False
        else:
            preset_info = PROVIDER_PRESETS.get(settings.provider_preset, {})
            has_key = (not preset_info.get("requires_api_key")) or bool(settings.api_key.strip())
            if settings.active_mode == "online" and settings.chat_model.strip() and has_key:
                model = settings.chat_model.strip()
                status = ServerStatus(online=True, provider_preset=settings.provider_preset, models=[model])
                use_llm = True
            else:
                status = check_server(settings, timeout=2.0)
                model = settings.chat_model or (status.models[0] if status.models else "")
                use_llm = bool(status.online and model)

        # Ultra-fast instant-data cache hit skips retrieval & answer formatting completely (<2ms)
        ans_cache_key = (doc_sig, query.lower(), payload.tables_first, settings.top_k)
        cached_fast = answer_cache.get(ans_cache_key) if not use_llm else None

        if cached_fast is not None:
            retrieved = None
            citations = cached_fast["citations"]
            precomputed_reply = cached_fast["reply"]
        else:
            retrieved = (
                _get_retriever(active_docs).search(query, top_k=settings.top_k, tables_first=payload.tables_first)
                if active_docs
                else None
            )
            citations = [c.to_dict() for c in retrieved.citations] if retrieved else []
            precomputed_reply = None

        def _stream() -> Iterator[str]:
            mode = settings.active_mode if use_llm else ("data" if payload.data_only else "offline")
            yield _sse(
                "meta",
                {
                    "session_id": sid,
                    "mode": mode,
                    "model": model if use_llm else ("Instant Data Reply" if payload.data_only else "Data Search (Offline)"),
                    "citations": citations,
                    "cache_hit": cached_fast is not None,
                },
            )

            if not use_llm:
                reply = precomputed_reply
                if reply is None:
                    reply = build_data_reply(retrieved, query, doc_names=doc_names, zero_text_docs=zero_text_docs)
                    answer_cache.set(ans_cache_key, {"reply": reply, "citations": citations})
                if not payload.data_only and settings.active_mode != "offline" and status.error:
                    reply = f"> **{settings.provider_preset} Notice:** {status.error}\n\n{reply}"
                yield _sse("token", {"text": reply})
                saved = store.add_message(sid, "assistant", reply, citations=citations, mode=mode)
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
                fallback = build_data_reply(retrieved, query, doc_names=doc_names, zero_text_docs=zero_text_docs)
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
