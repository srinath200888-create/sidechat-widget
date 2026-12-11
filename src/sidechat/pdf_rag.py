"""Document ingestion (PDF, DOCX, CSV, TXT, MD), structured table extraction, exports & hybrid RAG."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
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
_HEADING_RE = re.compile(
    r"^(?:Chapter\s+\d+|CHAPTER\s+[IVX0-9]+|Part\s+[IVX0-9]+|Section\s+\d+(?:\.\d+)*|\d+(?:\.\d+){0,2}\s+[A-Z])[A-Za-z0-9 ,:&/'()-]{2,65}$"
)
_BROAD_QUERY_RE = re.compile(
    r"\b(whole|entire|full\s*book|full\s*context|book|everything|combined|all\s+chapters?|all\s+sections?|all\s+pages?|complete\s+summary|overview|summarize|takeaways)\b",
    re.IGNORECASE,
)


def compute_hash(raw_bytes: bytes) -> str:
    return hashlib.sha256(raw_bytes).hexdigest()


def _clean_text(text: str) -> str:
    clean = text.replace("\x00", "")
    lines = [_MULTISPACE_RE.sub(" ", line).strip() for line in clean.splitlines()]
    return _MULTINEWLINE_RE.sub("\n\n", "\n".join(lines)).strip()


def _decode_text(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _clean_table_cell(raw: object) -> str:
    txt = re.sub(r"(?:^|\s)_+(?=\s|$)", " ", str(raw or ""))
    return " ".join(txt.split())


def _normalize_table(
    raw_rows: list[list[object]],
    *,
    min_cols: int = 2,
    min_rows: int = 1,
    strict: bool = False,
) -> tuple[list[str], list[list[str]]] | None:
    cleaned = [
        cells
        for row in raw_rows[:1200]
        if any((cells := [_clean_table_cell(c) for c in row]))
    ]
    if len(cleaned) < min_rows + 1:
        return None
    width = max(len(r) for r in cleaned)
    if width > 35:
        return None
    padded = [r + [""] * (width - len(r)) for r in cleaned]
    keep = [c for c in range(width) if any(r[c] for r in padded)]
    if len(keep) < min_cols or len(keep) > 30:
        return None
    filtered = [[r[c] for c in keep] for r in padded]
    while len(filtered) >= 3:
        r0_txt = " ".join(c for c in filtered[0] if c).lower()
        ne0 = sum(1 for c in filtered[0] if c)
        ne1 = sum(1 for c in filtered[1] if c)
        looks_banner = strict and bool(re.match(r"^(chapter|section|table|figure)\s+\d+(?:\.\d+)?\b", r0_txt))
        if looks_banner or (ne0 <= max(1, len(keep) // 2) and ne1 >= max(ne0 + 1, len(keep) - 1)):
            filtered.pop(0)
        else:
            break
    if strict:
        while len(filtered) >= 3:
            last_txt = " ".join(c for c in filtered[-1] if c).lower()
            ne_last = sum(1 for c in filtered[-1] if c)
            if re.match(r"^(note|source|footnote)\b", last_txt) or ne_last <= max(1, len(keep) // 2):
                filtered.pop()
            else:
                break
        if len(filtered) < min_rows + 1:
            return None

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
        batch_size = 22
        if len(rows) <= batch_size:
            summary = (
                f"Table {tbl.table_id} ({section_label}, {tbl.row_count} rows, columns: {', '.join(columns)}):\n"
                f"{tbl.to_markdown(max_rows=batch_size)}"
            )
            chunks.extend(
                _split_chunks(
                    summary,
                    page_number,
                    section_label,
                    chunk_size=2000,
                    has_table=True,
                    table_id=table_id,
                    prefix=f"{table_id}_",
                )
            )
        else:
            for r_start in range(0, min(len(rows), 1000), batch_size):
                sub_tbl = ExtractedTable(
                    table_id=table_id,
                    page_number=page_number,
                    section_label=section_label,
                    columns=columns,
                    rows=rows[r_start : r_start + batch_size],
                )
                part_txt = (
                    f"Table {tbl.table_id} ({section_label}, rows {r_start + 1}-{r_start + len(sub_tbl.rows)} of {tbl.row_count}, "
                    f"columns: {', '.join(columns)}):\n{sub_tbl.to_markdown(max_rows=batch_size)}"
                )
                chunks.extend(
                    _split_chunks(
                        part_txt,
                        page_number,
                        section_label,
                        chunk_size=2200,
                        has_table=True,
                        table_id=table_id,
                        prefix=f"{table_id}_r{r_start}_",
                    )
                )


def _extract_column_ordered_text(page: Any) -> str:
    """Extract PDF page text in human column reading order (handles 1, 2, and 3 columns cleanly)."""
    try:
        blocks = page.get_text("blocks") or []
    except Exception:
        return _clean_text(page.get_text("text") or "")

    text_blocks = [
        (float(b[0]), float(b[1]), float(b[2]), float(b[3]), _clean_text(str(b[4] or "")))
        for b in blocks
        if len(b) >= 7 and b[6] == 0 and str(b[4] or "").strip()
    ]
    if len(text_blocks) <= 1:
        return _clean_text(page.get_text("text") or "")

    pw = float(getattr(page.rect, "width", 595.0) or 595.0)
    left_narrow = [b for b in text_blocks if (b[2] - b[0]) < pw * 0.49 and b[2] <= pw * 0.55 and len(b[4]) > 25]
    right_narrow = [b for b in text_blocks if (b[2] - b[0]) < pw * 0.49 and b[0] >= pw * 0.45 and len(b[4]) > 25]

    is_multi_col = False
    if len(left_narrow) >= 1 and len(right_narrow) >= 1:
        l_top, l_bot = min(b[1] for b in left_narrow), max(b[3] for b in left_narrow)
        r_top, r_bot = min(b[1] for b in right_narrow), max(b[3] for b in right_narrow)
        if min(l_bot, r_bot) > max(l_top, r_top) + 12.0:
            is_multi_col = True

    if not is_multi_col:
        ordered = sorted(text_blocks, key=lambda b: (round(b[1], 1), b[0]))
        return _clean_text("\n\n".join(b[4] for b in ordered if b[4]))

    def _sort_zone(zone: list[tuple[float, float, float, float, str]]) -> list[str]:
        if len(zone) <= 1:
            return [b[4] for b in zone]
        c0 = [b for b in zone if ((b[0] + b[2]) * 0.5) < pw * 0.34]
        c1 = [b for b in zone if pw * 0.34 <= ((b[0] + b[2]) * 0.5) < pw * 0.67]
        c2 = [b for b in zone if ((b[0] + b[2]) * 0.5) >= pw * 0.67]
        if c0 and c1 and c2:
            groups = [c0, c1, c2]
        else:
            left = [b for b in zone if ((b[0] + b[2]) * 0.5) < pw * 0.50]
            right = [b for b in zone if ((b[0] + b[2]) * 0.5) >= pw * 0.50]
            groups = [left, right]
        out: list[str] = []
        for g in groups:
            g.sort(key=lambda b: (b[1], b[0]))
            out.extend(b[4] for b in g if b[4])
        return out

    # Partition around full-width spanning headings/footers
    by_y = sorted(text_blocks, key=lambda b: (b[1], b[0]))
    result_chunks: list[str] = []
    zone_buf: list[tuple[float, float, float, float, str]] = []
    for blk in by_y:
        is_span = (blk[2] - blk[0]) >= pw * 0.60
        if is_span:
            if zone_buf:
                result_chunks.extend(_sort_zone(zone_buf))
                zone_buf = []
            result_chunks.append(blk[4])
        else:
            zone_buf.append(blk)
    if zone_buf:
        result_chunks.extend(_sort_zone(zone_buf))
    return _clean_text("\n\n".join(result_chunks))


def _detect_heading(text: str) -> str | None:
    for line in text.splitlines()[:4]:
        ln = line.strip()
        if 4 <= len(ln) <= 72 and _HEADING_RE.match(ln):
            return ln
    return None


def _looks_tabular_text(text: str, page: Any = None) -> bool:
    multi_col_lines = sum(1 for ln in text.splitlines() if len(re.split(r"\s{3,}|\t", ln.strip())) >= 3)
    if multi_col_lines >= 4:
        return True
    if page is not None:
        try:
            words = page.get_text("words") or []
            if len(words) >= 10:
                by_y: dict[int, list[Any]] = {}
                for w in words:
                    by_y.setdefault(round(float(w[1]) / 4.0), []).append(w)
                aligned_rows = 0
                for ws in by_y.values():
                    if len(ws) < 3:
                        continue
                    ws.sort(key=lambda w: float(w[0]))
                    cols = 1 + sum(1 for a, b in zip(ws, ws[1:]) if float(b[0]) - float(a[2]) > 22.0)
                    if cols >= 3:
                        aligned_rows += 1
                        if aligned_rows >= 3:
                            return True
        except Exception:
            pass
    return False


def _is_real_table(cols: list[str], rows: list[list[str]], *, strict: bool = False) -> bool:
    if len(cols) > 25 or not rows:
        return False
    if strict:
        if len(rows) < 2 or len(cols) > 14:
            return False
        auto_cols = sum(1 for c in cols if re.match(r"^col_\d+$", c))
        if (auto_cols / max(len(cols), 1)) >= 0.35:
            return False
        frag_headers = sum(1 for c in cols if len(c.strip()) <= 2 and c.strip().isalpha())
        if frag_headers >= 2:
            return False
        non_empty = [c for r in rows[:15] for c in r if c]
        if not non_empty:
            return False
        cell_lens = sorted(len(c) for c in non_empty)
        med_len = cell_lens[len(cell_lens) // 2]
        if med_len > 42:
            return False
        if len(cols) == 2 and (len(rows) < 3 or (sum(cell_lens) / len(cell_lens)) > 28):
            return False
        word_counts = sorted(len(c.split()) for c in non_empty)
        median_words = word_counts[len(word_counts) // 2]
        numeric_like = sum(1 for c in non_empty if re.search(r"^\$?[-+]?\d[\d,]*(?:\.\d+)?%?$", c.strip()))
        num_ratio = numeric_like / len(non_empty)
        if median_words >= 4 and num_ratio < 0.20:
            return False
        if num_ratio < 0.15 and (len(cols) > 6 or median_words > 2 or med_len > 22):
            return False
    return True


_WIN_OCR_PS = r'''
param([string]$Folder)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[void][Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($op, $resType) {
    $m = $asTaskGeneric.MakeGenericMethod($resType)
    $t = $m.Invoke($null, @($op))
    $t.Wait()
    return $t.Result
}
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) { exit 2 }
$files = Get-ChildItem -LiteralPath $Folder -Filter "*.png" | Sort-Object Name
foreach ($f in $files) {
    $stream = $null
    $bmp = $null
    try {
        $sf = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($f.FullName)) ([Windows.Storage.StorageFile])
        $stream = Await ($sf.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bmp = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        Write-Output ("<<<PAGE:" + $f.BaseName + ">>>")
        if ($res.Lines -and $res.Lines.Count -gt 0) {
            ($res.Lines | ForEach-Object { $_.Text }) -join "`n"
        } elseif ($res.Text) {
            Write-Output $res.Text
        }
    } finally {
        if ($bmp) { $bmp.Dispose() }
        if ($stream) { $stream.Dispose() }
    }
}
'''


def _ocr_sparse_pdf_pages(doc: Any, page_nums: list[int]) -> dict[int, str]:
    """Run local OCR on scanned/image PDF pages without a native text layer."""
    max_pages = max(0, int(os.getenv("SIDECHAT_MAX_OCR_PAGES", "300")))
    targets = page_nums[:max_pages]
    if not targets:
        return {}

    extracted: dict[int, str] = {}
    if os.name == "nt":
        batch_size = 45
        for start in range(0, len(targets), batch_size):
            batch = targets[start : start + batch_size]
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tdir = Path(tmp)
                    for p_num in batch:
                        pix = doc[p_num - 1].get_pixmap(dpi=135, alpha=False)
                        (tdir / f"{p_num:05d}.png").write_bytes(pix.tobytes("png"))
                    ps_file = tdir / "ocr.ps1"
                    ps_file.write_text(_WIN_OCR_PS, encoding="utf-8")
                    res = subprocess.run(
                        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_file), str(tdir)],
                        capture_output=True,
                        text=True,
                        timeout=90,
                    )
                    if res.returncode != 0 or not res.stdout:
                        continue
                    cur_page: int | None = None
                    buf: list[str] = []
                    for line in res.stdout.splitlines():
                        m = re.match(r"^<<<PAGE:(\d+)>>>$", line.strip())
                        if m:
                            if cur_page is not None and buf:
                                txt = _clean_text("\n".join(buf))
                                if txt:
                                    extracted[cur_page] = txt
                            cur_page = int(m.group(1))
                            buf = []
                        elif cur_page is not None:
                            buf.append(line)
                    if cur_page is not None and buf:
                        txt = _clean_text("\n".join(buf))
                        if txt:
                            extracted[cur_page] = txt
            except Exception:
                continue
        return extracted

    if shutil.which("tesseract"):
        for p_num in targets:
            try:
                tp = doc[p_num - 1].get_textpage_ocr(language="eng", dpi=140, full=True)
                txt = _clean_text(doc[p_num - 1].get_text("text", textpage=tp) or "")
                if txt:
                    extracted[p_num] = txt
            except Exception:
                continue
    return extracted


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
    toc: list[dict[str, Any]] = []

    if ext == ".pdf":
        with pymupdf.open(stream=raw_bytes, filetype="pdf") as doc:
            total_pages = len(doc)
            try:
                raw_toc = doc.get_toc(simple=True) or []
            except Exception:
                raw_toc = []
            toc_by_page: dict[int, str] = {}
            for item in raw_toc[:250]:
                if len(item) >= 3:
                    lv, ttl, pg = int(item[0]), _clean_text(str(item[1] or ""))[:75], int(item[2])
                    if ttl and 1 <= pg <= total_pages:
                        toc.append({"level": lv, "title": ttl, "page": pg})
                        toc_by_page.setdefault(pg, ttl)

            sparse_pages: list[int] = []
            for p_num in range(1, total_pages + 1):
                page = doc[p_num - 1]
                text = _extract_column_ordered_text(page)
                detected_h = toc_by_page.get(p_num) or _detect_heading(text)
                label = f"Page {p_num} · {detected_h[:36]}" if detected_h else f"Page {p_num}"
                page_labels[p_num] = label
                if not raw_toc and detected_h and len(toc) < 150:
                    toc.append({"level": 1, "title": detected_h, "page": p_num})

                if text:
                    page_texts[p_num] = text
                    chunks.extend(_split_chunks(text, p_num, label))
                if len(text) < 25:
                    sparse_pages.append(p_num)

                if hasattr(page, "find_tables") and (text or page.get_drawings()):
                    t_idx = 1
                    extracted_any = False
                    try:
                        finder = page.find_tables()
                        for raw_tbl in getattr(finder, "tables", []):
                            norm = _normalize_table(raw_tbl.extract())
                            if not norm or not _is_real_table(norm[0], norm[1]):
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
                            extracted_any = True
                    except Exception:
                        pass

                    if not extracted_any and _looks_tabular_text(text, page):
                        try:
                            finder_txt = page.find_tables(strategy="text")
                            for raw_tbl in getattr(finder_txt, "tables", []):
                                norm = _normalize_table(raw_tbl.extract(), min_rows=2, strict=True)
                                if not norm or not _is_real_table(norm[0], norm[1], strict=True):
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
                        except Exception:
                            pass

            if sparse_pages:
                ocr_map = _ocr_sparse_pdf_pages(doc, sparse_pages)
                for p_num, ocr_txt in ocr_map.items():
                    if len(ocr_txt) > len(page_texts.get(p_num, "")):
                        page_texts[p_num] = ocr_txt
                        page_labels[p_num] = f"Page {p_num} (OCR)"
                        chunks.extend(_split_chunks(ocr_txt, p_num, page_labels[p_num]))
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
        toc=toc,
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


def render_pdf_bytes_png(pdf_bytes: bytes, page_number: int, dpi: int = 150) -> bytes:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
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
        self._doc_entry_idxs: dict[str, list[int]] = {}
        self._table_lookup: dict[tuple[str, str], tuple[str, str, ExtractedTable]] = {}
        self._table_search_rows: list[tuple[str, str, str, ExtractedTable, str, set[str]]] = []
        for doc in docs:
            for tbl in doc.tables:
                self._table_lookup[(doc.doc_id, tbl.table_id)] = (doc.doc_id, doc.filename, tbl)
                t_blob = " ".join(
                    [doc.filename, tbl.section_label, tbl.table_id, *tbl.columns, *(cell for r in tbl.rows for cell in r)]
                ).lower()
                self._table_search_rows.append((doc.doc_id, doc.filename, doc.file_ext, tbl, t_blob, set(_TOKEN_RE.findall(t_blob))))
            doc_idxs: list[int] = []
            for ch in doc.chunks:
                txt = f"{doc.filename} {ch.section_label} {ch.text}".lower()
                idx_pos = len(self.entries)
                doc_idxs.append(idx_pos)
                self.entries.append(
                    _Entry(
                        doc_id=doc.doc_id,
                        filename=doc.filename,
                        file_ext=doc.file_ext,
                        chunk=ch,
                        tokens=set(_TOKEN_RE.findall(txt)),
                    )
                )
            if doc_idxs:
                self._doc_entry_idxs[doc.doc_id] = doc_idxs
        self._vec: TfidfVectorizer | None = None
        self._mat = None
        self._inverted: dict[str, list[int]] = {}
        for idx, e in enumerate(self.entries):
            for tok in e.tokens:
                self._inverted.setdefault(tok, []).append(idx)
        if self.entries:
            self._vec = TfidfVectorizer(
                ngram_range=(1, 2),
                sublinear_tf=True,
                token_pattern=r"(?u)\b[a-zA-Z0-9][a-zA-Z0-9_-]*\b",
            )
            self._mat = self._vec.fit_transform([e.chunk.text for e in self.entries])

    def _build_book_outline(self) -> list[str]:
        outline: list[str] = []
        for doc in self.docs:
            raw_toc = doc.toc or []
            top_only = [t for t in raw_toc if int(t.get("level", 1)) == 1]
            chosen = top_only if len(top_only) >= 3 else raw_toc
            if len(chosen) > 26:
                idxs = sorted({round(i * (len(chosen) - 1) / 25) for i in range(26)})
                chosen = [chosen[i] for i in idxs]
            toc_bits = [f"p.{t['page']}: {t['title']}" for t in chosen[:26]]
            head = f"{doc.filename} ({doc.total_pages} pages, {len(doc.tables)} tables)"
            if toc_bits:
                outline.append(f"{head} -> Chapters/Sections: " + " | ".join(toc_bits))
            else:
                sample_labels = [doc.page_labels.get(p, f"Page {p}") for p in range(1, min(doc.total_pages, 6) + 1)]
                outline.append(f"{head} -> Starts at: " + ", ".join(sample_labels[:4]))
        return outline

    def search(self, query: str, *, top_k: int = 5, tables_first: bool = False) -> RetrievedContext:
        if not self.entries or not query.strip():
            return RetrievedContext(query=query, citations=[], tables=[], book_outline=self._build_book_outline())

        assert self._vec is not None and self._mat is not None
        q_vec = self._vec.transform([query])
        tfidf_scores = cosine_similarity(q_vec, self._mat).ravel()

        q_tokens = set(_TOKEN_RE.findall(query.lower()))
        token_scores = np.zeros(len(self.entries), dtype=np.float32)
        if q_tokens:
            inv = 1.0 / float(len(q_tokens))
            for tok in q_tokens:
                for idx in self._inverted.get(tok, ()):
                    token_scores[idx] += inv

        combined = 0.68 * tfidf_scores + 0.32 * token_scores
        if tables_first:
            for i, e in enumerate(self.entries):
                if e.chunk.has_table:
                    combined[i] += 0.25

        broad = bool(_BROAD_QUERY_RE.search(query))
        eff_k = max(top_k, min(12, max(8, len(self.docs) * 4))) if broad else top_k

        selected: list[int] = []
        used: set[int] = set()
        if broad and self._doc_entry_idxs:
            # Spread anchors evenly across the full book / every active doc so whole-book queries cover start->mid->end
            per_doc = max(2, eff_k // max(1, len(self._doc_entry_idxs)))
            for doc in self.docs:
                d_idxs = self._doc_entry_idxs.get(doc.doc_id, [])
                if not d_idxs:
                    continue
                if len(d_idxs) <= per_doc:
                    picks = d_idxs
                else:
                    step = (len(d_idxs) - 1) / float(max(per_doc - 1, 1))
                    picks = [d_idxs[min(len(d_idxs) - 1, round(j * step))] for j in range(per_doc)]
                for idx in picks:
                    if idx not in used:
                        used.add(idx)
                        selected.append(idx)

        ranked = sorted(range(len(self.entries)), key=lambda i: float(combined[i]), reverse=True)
        for i in ranked:
            if len(selected) >= eff_k:
                break
            if combined[i] <= 0.0 and selected:
                break
            if i not in used:
                used.add(i)
                selected.append(i)
        if not selected:
            selected = list(range(min(eff_k, len(self.entries))))

        citations: list[ChatCitation] = []
        matched_tables: list[tuple[str, str, ExtractedTable]] = []
        seen_t: set[tuple[str, str]] = set()
        cited_pages: set[tuple[str, int]] = set()

        for num, i in enumerate(selected, start=1):
            e = self.entries[i]
            cited_pages.add((e.doc_id, e.chunk.page_number))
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

        # Direct column/row matching across all tables in the book
        if self._table_search_rows:
            tbl_hits: list[tuple[float, str, str, str, ExtractedTable]] = []
            for doc_id, fname, fext, tbl, blob, t_tokens in self._table_search_rows:
                col_txt = " ".join(tbl.columns).lower()
                sc = sum(3.0 for t in q_tokens if t in col_txt) + sum(1.5 for t in q_tokens if t in t_tokens)
                if tables_first or broad:
                    sc += 0.2
                if sc > 0:
                    tbl_hits.append((sc, doc_id, fname, fext, tbl))
            tbl_hits.sort(key=lambda x: x[0], reverse=True)
            for sc, doc_id, fname, fext, tbl in tbl_hits:
                tkey = (doc_id, tbl.table_id)
                if tkey not in seen_t and len(matched_tables) < 4:
                    seen_t.add(tkey)
                    matched_tables.append((doc_id, fname, tbl))
                    if (doc_id, tbl.page_number) not in cited_pages and len(citations) < 14:
                        cited_pages.add((doc_id, tbl.page_number))
                        citations.append(
                            ChatCitation(
                                source_num=len(citations) + 1,
                                doc_id=doc_id,
                                filename=fname,
                                file_ext=fext,
                                page_number=tbl.page_number,
                                section_label=tbl.section_label,
                                score=round(float(sc), 4),
                                snippet=f"Table {tbl.table_id} ({tbl.section_label}):\n{tbl.to_markdown(max_rows=10)}",
                                table_id=tbl.table_id,
                            )
                        )

        return RetrievedContext(
            query=query,
            citations=citations,
            tables=matched_tables,
            book_outline=self._build_book_outline(),
        )
