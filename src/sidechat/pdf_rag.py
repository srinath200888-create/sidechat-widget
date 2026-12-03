"""Document ingestion (PDF, DOCX, CSV, TXT, MD), structured table extraction, exports & hybrid RAG."""

from __future__ import annotations

import hashlib
import io
import json
import re
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import docx
import numpy as np
import pandas as pd
import pymupdf
from docx.table import Table as DocxTable
from docx.text.paragraph import Paragraph as DocxParagraph
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from sidechat.models import (
    ChatCitation,
    DocumentIndex,
    ExtractedTable,
    RetrievedContext,
    TextChunk,
)

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".markdown", ".csv"}

_MULTISPACE_RE = re.compile(r"[ \t]+")
_MULTINEWLINE_RE = re.compile(r"\n{3,}")
_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*")


def compute_hash(raw_bytes: bytes) -> str:
    return hashlib.sha256(raw_bytes).hexdigest()


def _clean_text(text: str) -> str:
    lines = [_MULTISPACE_RE.sub(" ", line).strip() for line in text.splitlines()]
    return _MULTINEWLINE_RE.sub("\n\n", "\n".join(lines)).strip()


def _decode_text(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _normalize_table(
    raw_rows: list[list[object]],
    *,
    min_cols: int = 2,
    min_rows: int = 1,
) -> tuple[list[str], list[list[str]]] | None:
    cleaned = [
        cells
        for row in raw_rows
        if any((cells := [" ".join(str(c or "").split()) for c in row]))
    ]
    if len(cleaned) < min_rows + 1:
        return None
    width = max(len(r) for r in cleaned)
    padded = [r + [""] * (width - len(r)) for r in cleaned]
    keep = [c for c in range(width) if any(r[c] for r in padded)]
    if len(keep) < min_cols:
        return None
    filtered = [[r[c] for c in keep] for r in padded]

    seen: dict[str, int] = {}
    headers: list[str] = []
    for idx, name in enumerate(filtered[0], start=1):
        base = name or f"col_{idx}"
        cnt = seen.get(base, 0) + 1
        seen[base] = cnt
        headers.append(base if cnt == 1 else f"{base}_{cnt}")
    return headers, filtered[1:]


def _split_chunks(
    text: str,
    page_number: int,
    section_label: str,
    *,
    chunk_size: int = 1150,
    overlap: int = 180,
    has_table: bool = False,
    table_id: str | None = None,
    prefix: str = "p",
) -> list[TextChunk]:
    cleaned = _clean_text(text)
    if not cleaned:
        return []
    chunks: list[TextChunk] = []
    start = 0
    idx = 0
    n = len(cleaned)
    while start < n:
        end = min(start + chunk_size, n)
        if end < n:
            min_pos = start + (end - start) // 2
            for delim in ("\n\n", "\n", ". ", " "):
                pos = cleaned.rfind(delim, min_pos, end)
                if pos != -1:
                    end = pos + (1 if delim == ". " else 0)
                    break
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(
                TextChunk(
                    chunk_id=f"{prefix}{page_number}_c{idx}",
                    page_number=page_number,
                    section_label=section_label,
                    text=piece,
                    has_table=has_table,
                    table_id=table_id,
                )
            )
            idx += 1
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def _add_table(
    tables: list[ExtractedTable],
    chunks: list[TextChunk],
    *,
    table_id: str,
    page_number: int,
    section_label: str,
    columns: list[str],
    rows: list[list[str]],
    add_chunk: bool = True,
) -> None:
    tbl = ExtractedTable(
        table_id=table_id,
        page_number=page_number,
        section_label=section_label,
        columns=columns,
        rows=rows,
    )
    tables.append(tbl)
    if add_chunk:
        summary = (
            f"Table {tbl.table_id} ({section_label}, {tbl.row_count} rows, columns: {', '.join(columns)}):\n"
            f"{tbl.to_markdown(max_rows=35)}"
        )
        chunks.extend(
            _split_chunks(
                summary,
                page_number,
                section_label,
                chunk_size=1800,
                has_table=True,
                table_id=table_id,
                prefix=f"{table_id}_",
            )
        )


def parse_document_bytes(raw_bytes: bytes, filename: str, *, doc_id: str | None = None) -> DocumentIndex:
    """Parse PDF, DOCX, CSV, TXT, or Markdown bytes into searchable text chunks and structured tables."""
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(
            f"Unsupported file type '{ext}'. Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
        )

    assigned_id = doc_id or uuid.uuid4().hex[:12]
    fhash = compute_hash(raw_bytes)
    page_texts: dict[int, str] = {}
    page_labels: dict[int, str] = {}
    chunks: list[TextChunk] = []
    tables: list[ExtractedTable] = []

    if ext == ".pdf":
        with pymupdf.open(stream=raw_bytes, filetype="pdf") as doc:
            total_pages = len(doc)
            for p_num in range(1, total_pages + 1):
                page = doc[p_num - 1]
                label = f"Page {p_num}"
                page_labels[p_num] = label
                text = _clean_text(page.get_text("text") or "")
                if text:
                    page_texts[p_num] = text
                    chunks.extend(_split_chunks(text, p_num, label))

                if hasattr(page, "find_tables"):
                    finder = page.find_tables()
                    t_idx = 1
                    for raw_tbl in getattr(finder, "tables", []):
                        norm = _normalize_table(raw_tbl.extract())
                        if not norm:
                            continue
                        cols, rows = norm
                        _add_table(
                            tables,
                            chunks,
                            table_id=f"p{p_num}_t{t_idx}",
                            page_number=p_num,
                            section_label=label,
                            columns=cols,
                            rows=rows,
                        )
                        t_idx += 1
    elif ext == ".docx":
        word_doc = docx.Document(io.BytesIO(raw_bytes))
        sec = 1
        label = "Section 1"
        buf: list[str] = []
        t_on_sec = 0

        def _flush() -> None:
            nonlocal buf
            joined = _clean_text("\n".join(buf))
            if joined:
                page_texts[sec] = joined
                page_labels[sec] = label
                chunks.extend(_split_chunks(joined, sec, label))
            buf = []

        for item in word_doc.iter_inner_content():
            if isinstance(item, DocxParagraph):
                txt = item.text.strip()
                if not txt:
                    continue
                style = ((item.style.name if item.style else "") or "").lower()
                if style.startswith("heading") and style[-1:] in ("1", "2") and (buf or t_on_sec):
                    _flush()
                    sec += 1
                    t_on_sec = 0
                    label = txt[:55]
                elif style.startswith("heading") and not buf:
                    label = txt[:55]
                elif sum(len(x) for x in buf) > 2400:
                    _flush()
                    sec += 1
                    t_on_sec = 0
                    label = f"Section {sec}"
                buf.append(txt)
            elif isinstance(item, DocxTable):
                norm = _normalize_table([[c.text for c in r.cells] for r in item.rows], min_cols=1)
                if not norm:
                    continue
                cols, rows = norm
                t_on_sec += 1
                page_labels.setdefault(sec, label)
                _add_table(
                    tables,
                    chunks,
                    table_id=f"s{sec}_t{t_on_sec}",
                    page_number=sec,
                    section_label=label,
                    columns=cols,
                    rows=rows,
                )
        _flush()
        total_pages = max(page_labels.keys(), default=1)
        page_labels.setdefault(1, "Section 1")
    elif ext == ".csv":
        df = pd.read_csv(io.StringIO(_decode_text(raw_bytes)), dtype=str, keep_default_na=False)
        cols = [" ".join(str(c).split()) or f"col_{i+1}" for i, c in enumerate(df.columns)]
        rows = [[" ".join(str(cell).split()) for cell in r] for r in df.values.tolist()]
        if cols and rows:
            _add_table(
                tables,
                chunks,
                table_id="csv_t1",
                page_number=1,
                section_label="Full CSV",
                columns=cols,
                rows=rows,
                add_chunk=False,
            )
        batch_size = 25
        for idx, start in enumerate(range(0, max(len(rows), 1), batch_size), start=1):
            sub = rows[start : start + batch_size]
            label = f"Rows {start + 1}-{start + len(sub)}" if sub else "Empty CSV"
            page_labels[idx] = label
            slice_tbl = ExtractedTable("csv_t1", idx, label, cols, sub)
            md = slice_tbl.to_markdown(max_rows=batch_size) if sub else f"Columns: {', '.join(cols)}"
            page_texts[idx] = md
            chunks.extend(
                _split_chunks(md, idx, label, chunk_size=2000, has_table=True, table_id="csv_t1", prefix="r")
            )
        total_pages = max(page_labels.keys(), default=1)
    else:
        raw_text = _decode_text(raw_bytes)
        sec = 1
        label = "Section 1"
        buf_lines: list[str] = []
        for line in raw_text.splitlines():
            m = re.match(r"^#{1,3}\s+(.+)$", line.strip()) if ext in (".md", ".markdown") else None
            if m and buf_lines:
                joined = _clean_text("\n".join(buf_lines))
                if joined:
                    page_texts[sec] = joined
                    page_labels[sec] = label
                    chunks.extend(_split_chunks(joined, sec, label))
                sec += 1
                label = m.group(1).strip()[:55]
                buf_lines = []
            elif m:
                label = m.group(1).strip()[:55]
            elif sum(len(x) for x in buf_lines) > 2400 and not line.strip():
                joined = _clean_text("\n".join(buf_lines))
                if joined:
                    page_texts[sec] = joined
                    page_labels[sec] = label
                    chunks.extend(_split_chunks(joined, sec, label))
                sec += 1
                label = f"Section {sec}"
                buf_lines = []
            buf_lines.append(line)
        joined = _clean_text("\n".join(buf_lines))
        if joined:
            page_texts[sec] = joined
            page_labels[sec] = label
            chunks.extend(_split_chunks(joined, sec, label))
        total_pages = max(page_labels.keys(), default=1)
        page_labels.setdefault(1, "Section 1")

    starters = [f"Summarize the key takeaways from {filename}."]
    if tables:
        starters.append(
            f"Break down the metrics in table {tables[0].table_id} ({tables[0].section_label})."
        )
    else:
        starters.append(f"What key numbers, dates, or action items appear in {filename}?")
    starters.append(f"What risks, deadlines, or important policies are mentioned in {filename}?")

    return DocumentIndex(
        doc_id=assigned_id,
        filename=filename,
        file_ext=ext,
        file_hash=fhash,
        file_size_bytes=len(raw_bytes),
        total_pages=total_pages,
        page_texts=page_texts,
        page_labels=page_labels,
        chunks=chunks,
        tables=tables,
        starter_questions=starters[:3],
    )


def save_index(index: DocumentIndex, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(index.to_dict(), ensure_ascii=False), encoding="utf-8")


def load_index(path: Path) -> DocumentIndex:
    return DocumentIndex.from_dict(json.loads(path.read_text(encoding="utf-8")))


def render_pdf_page_png(pdf_path: Path, page_number: int, dpi: int = 150) -> bytes:
    with pymupdf.open(pdf_path) as doc:
        if page_number < 1 or page_number > len(doc):
            raise IndexError(f"Page {page_number} out of range (1..{len(doc)})")
        pix = doc[page_number - 1].get_pixmap(dpi=dpi, alpha=False)
        return pix.tobytes("png")


# ─── Table Exports ────────────────────────────────────────────────────────────


def table_to_dataframe(tbl: ExtractedTable) -> pd.DataFrame:
    return pd.DataFrame(tbl.rows, columns=tbl.columns)


def summarize_table(tbl: ExtractedTable) -> dict[str, Any]:
    df = table_to_dataframe(tbl)
    if df.empty:
        return {"rows": 0, "columns": len(tbl.columns), "numeric_cols": []}
    numeric_cols: list[str] = []
    for col in df.columns:
        cleaned = (
            df[col].astype(str).str.replace(",", "", regex=False).str.replace("$", "", regex=False).str.strip()
        )
        if pd.to_numeric(cleaned, errors="coerce").notna().sum() >= max(1, int(len(df) * 0.6)):
            numeric_cols.append(str(col))
    return {"rows": int(df.shape[0]), "columns": int(df.shape[1]), "numeric_cols": numeric_cols}


def table_to_csv_bytes(tbl: ExtractedTable) -> bytes:
    return table_to_dataframe(tbl).to_csv(index=False).encode("utf-8")


def table_to_json_bytes(tbl: ExtractedTable) -> bytes:
    return json.dumps(table_to_dataframe(tbl).to_dict(orient="records"), indent=2, ensure_ascii=False).encode("utf-8")


def all_tables_to_zip_bytes(filename: str, tables: list[ExtractedTable]) -> bytes:
    buf = io.BytesIO()
    manifest = {
        "source_document": filename,
        "tables": [
            {
                "file": f"{t.table_id}.csv",
                "table_id": t.table_id,
                "page_number": t.page_number,
                "rows": t.row_count,
                "columns": t.columns,
            }
            for t in tables
        ],
    }
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
        for t in tables:
            zf.writestr(f"{t.table_id}.csv", table_to_csv_bytes(t))
    return buf.getvalue()


# ─── Hybrid Retriever ─────────────────────────────────────────────────────────


@dataclass(slots=True)
class _Entry:
    doc_id: str
    filename: str
    file_ext: str
    chunk: TextChunk
    tokens: set[str]


class HybridRetriever:
    """Fast local TF-IDF + exact-ID retriever across uploaded documents."""

    def __init__(self, docs: list[DocumentIndex]) -> None:
        self.docs = docs
        self.entries: list[_Entry] = []
        self._table_lookup: dict[tuple[str, str], tuple[str, str, ExtractedTable]] = {}
        for doc in docs:
            for tbl in doc.tables:
                self._table_lookup[(doc.doc_id, tbl.table_id)] = (doc.doc_id, doc.filename, tbl)
            for ch in doc.chunks:
                txt = f"{doc.filename} {ch.section_label} {ch.text}".lower()
                self.entries.append(
                    _Entry(
                        doc_id=doc.doc_id,
                        filename=doc.filename,
                        file_ext=doc.file_ext,
                        chunk=ch,
                        tokens=set(_TOKEN_RE.findall(txt)),
                    )
                )
        self._vec: TfidfVectorizer | None = None
        self._mat = None
        if self.entries:
            self._vec = TfidfVectorizer(
                ngram_range=(1, 2),
                sublinear_tf=True,
                token_pattern=r"(?u)\b[a-zA-Z0-9][a-zA-Z0-9_-]*\b",
            )
            self._mat = self._vec.fit_transform([e.chunk.text for e in self.entries])

    def search(self, query: str, *, top_k: int = 5, tables_first: bool = False) -> RetrievedContext:
        if not self.entries or not query.strip():
            return RetrievedContext(query=query, citations=[], tables=[])

        assert self._vec is not None and self._mat is not None
        q_vec = self._vec.transform([query])
        tfidf_scores = cosine_similarity(q_vec, self._mat).ravel()

        q_tokens = set(_TOKEN_RE.findall(query.lower()))
        token_scores = np.zeros(len(self.entries), dtype=np.float32)
        if q_tokens:
            denom = float(len(q_tokens))
            for i, e in enumerate(self.entries):
                if e.tokens:
                    token_scores[i] = len(q_tokens & e.tokens) / denom

        combined = 0.68 * tfidf_scores + 0.32 * token_scores
        if tables_first:
            for i, e in enumerate(self.entries):
                if e.chunk.has_table:
                    combined[i] += 0.25

        ranked = sorted(range(len(self.entries)), key=lambda i: float(combined[i]), reverse=True)
        selected = [i for i in ranked if combined[i] > 0.0][:top_k]
        if not selected:
            selected = list(range(min(top_k, len(self.entries))))

        citations: list[ChatCitation] = []
        matched_tables: list[tuple[str, str, ExtractedTable]] = []
        seen_t: set[tuple[str, str]] = set()

        for num, i in enumerate(selected, start=1):
            e = self.entries[i]
            citations.append(
                ChatCitation(
                    source_num=num,
                    doc_id=e.doc_id,
                    filename=e.filename,
                    file_ext=e.file_ext,
                    page_number=e.chunk.page_number,
                    section_label=e.chunk.section_label,
                    score=round(float(combined[i]), 4),
                    snippet=e.chunk.text,
                    table_id=e.chunk.table_id,
                )
            )
            if e.chunk.table_id:
                tkey = (e.doc_id, e.chunk.table_id)
                if tkey in self._table_lookup and tkey not in seen_t:
                    seen_t.add(tkey)
                    matched_tables.append(self._table_lookup[tkey])

        return RetrievedContext(query=query, citations=citations, tables=matched_tables)
