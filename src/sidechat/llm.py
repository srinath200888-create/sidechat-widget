"""LLM client supporting Online APIs (OpenRouter, Gemini, Groq, OpenAI) and Local (LM Studio, Ollama)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any, Iterator
from urllib.parse import urlparse

import httpx
import pandas as pd
from openai import APIConnectionError, APIError, AuthenticationError, OpenAI

from sidechat.models import AppSettings, ExtractedTable, RetrievedContext

_THINK_RE = re.compile(r"<think>([\s\S]*?)</think>", re.IGNORECASE)
_QUERY_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._/%-]*")
_STOPWORDS = frozenset(
    {
        "a", "about", "an", "and", "answer", "are", "as", "at", "based", "be",
        "by", "can", "data", "did", "do", "doc", "docs", "document", "documents",
        "does", "explain", "file", "files", "for", "from", "give", "had", "has",
        "have", "how", "i", "in", "is", "it", "its", "list", "me", "mentioned",
        "of", "on", "or", "pdf", "pdfs", "please", "reply", "show", "tell",
        "that", "the", "their", "them", "these", "they", "this", "to", "was",
        "were", "what", "when", "where", "which", "who", "why", "with", "you",
        "your",
    }
)

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "gemini": {
        "mode": "online",
        "label": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "suggested_models": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"],
        "requires_api_key": True,
        "hint": "Free API key at aistudio.google.com — no local GPU needed.",
    },
    "groq": {
        "mode": "online",
        "label": "Groq Cloud",
        "base_url": "https://api.groq.com/openai/v1",
        "suggested_models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
        "requires_api_key": True,
        "hint": "Ultra-fast cloud inference with free tier at console.groq.com.",
    },
    "openrouter": {
        "mode": "online",
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "suggested_models": [
            "openrouter/free",
            "nvidia/nemotron-3.5-lightning:free",
            "google/gemma-4-26b-a4b-it:free",
            "google/gemma-4-31b-it:free",
        ],
        "requires_api_key": True,
        "hint": "One API key for free & paid cloud models at openrouter.ai. 'openrouter/free' auto-routes to available free models.",
    },
    "openai": {
        "mode": "online",
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "suggested_models": ["gpt-4o-mini", "gpt-4.1-mini", "gpt-4o"],
        "requires_api_key": True,
        "hint": "Connect using your OpenAI API key.",
    },
    "lmstudio": {
        "mode": "local",
        "label": "LM Studio",
        "base_url": "http://127.0.0.1:1234/v1",
        "suggested_models": [],
        "requires_api_key": False,
        "hint": "Local models on port 1234. Paste your LM Studio API token if Require Authentication is enabled.",
    },
    "ollama": {
        "mode": "local",
        "label": "Ollama",
        "base_url": "http://127.0.0.1:11434/v1",
        "suggested_models": ["llama3.2", "qwen2.5:7b", "gemma3:12b"],
        "requires_api_key": False,
        "hint": "Local Ollama server on port 11434.",
    },
    "custom": {
        "mode": "online",
        "label": "Custom OpenAI",
        "base_url": "http://127.0.0.1:8080/v1",
        "suggested_models": [],
        "requires_api_key": False,
        "hint": "Any OpenAI-compatible endpoint.",
    },
}


@dataclass(slots=True)
class LmsInfo:
    cli_available: bool = False
    server_running: bool = False
    downloaded_models: list[str] = field(default_factory=list)
    loaded_models: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ServerStatus:
    online: bool
    provider_preset: str
    models: list[str]
    auth_required: bool = False
    error: str | None = None


def probe_lms() -> LmsInfo:
    if not shutil.which("lms"):
        return LmsInfo(cli_available=False)
    info = LmsInfo(cli_available=True)
    try:
        st = subprocess.run(["lms", "status"], capture_output=True, text=True, timeout=2.5)
        info.server_running = bool(re.search(r"Server:\s+ON\b", st.stdout))
    except Exception:
        pass
    try:
        ps = subprocess.run(["lms", "ps", "--json"], capture_output=True, text=True, timeout=2.5)
        if ps.returncode == 0 and ps.stdout.strip().startswith("["):
            for item in json.loads(ps.stdout):
                ident = item.get("identifier") or item.get("modelKey")
                if ident:
                    info.loaded_models.append(str(ident))
    except Exception:
        pass
    try:
        ls = subprocess.run(["lms", "ls", "--json"], capture_output=True, text=True, timeout=2.5)
        if ls.returncode == 0 and ls.stdout.strip().startswith("["):
            for item in json.loads(ls.stdout):
                if item.get("type") == "embedding":
                    continue
                key = item.get("modelKey") or item.get("path")
                if key:
                    info.downloaded_models.append(str(key))
    except Exception:
        pass
    return info


def start_lms_server() -> tuple[bool, str]:
    if not shutil.which("lms"):
        return False, "LM Studio CLI ('lms') not found. Start the server inside the LM Studio app."
    try:
        res = subprocess.run(["lms", "server", "start"], capture_output=True, text=True, timeout=12)
        out = (res.stdout or res.stderr or "").strip()
        return res.returncode == 0, out or "LM Studio server started."
    except Exception as exc:
        return False, str(exc)


def load_lms_model(model_key: str) -> tuple[bool, str]:
    clean = model_key.strip()
    if not clean or clean.startswith("-"):
        return False, "Invalid model key."
    if not shutil.which("lms"):
        return False, "LM Studio CLI ('lms') not found."
    try:
        res = subprocess.run(["lms", "load", clean, "-y", "--auto"], capture_output=True, text=True, timeout=90)
        out = (res.stdout or res.stderr or "").strip()
        return res.returncode == 0, out or f"Loaded {clean}."
    except Exception as exc:
        return False, str(exc)


def normalize_base_url(base_url: str, preset: str = "") -> str:
    clean = base_url.strip()
    if not clean:
        return ""
    if preset == "gemini" or clean.endswith("/openai/"):
        return clean if clean.endswith("/") else f"{clean}/"
    clean = clean.rstrip("/")
    parsed = urlparse(clean)
    if parsed.path in ("", "/"):
        return f"{clean}/v1"
    return clean


def create_client(base_url: str, api_key: str = "", timeout: float = 20.0, max_retries: int = 0) -> OpenAI:
    clean_url = normalize_base_url(base_url)
    return OpenAI(
        base_url=clean_url,
        api_key=api_key.strip() or "not-needed",
        timeout=httpx.Timeout(timeout, connect=6.0),
        max_retries=max_retries,
    )


def check_server(settings: AppSettings, timeout: float = 2.0) -> ServerStatus:
    if settings.active_mode == "offline":
        return ServerStatus(online=False, provider_preset="offline", models=[], error="Offline Search active.")

    preset = settings.provider_preset
    info = PROVIDER_PRESETS.get(preset, PROVIDER_PRESETS["custom"])
    suggested = list(info.get("suggested_models", []))

    if info.get("requires_api_key") and not settings.api_key.strip():
        return ServerStatus(
            online=False,
            provider_preset=preset,
            models=suggested,
            auth_required=True,
            error=f"Paste your {info['label']} API key to connect.",
        )

    client = create_client(settings.base_url, settings.api_key, timeout=timeout, max_retries=0)
    try:
        resp = client.models.list()
        models = [m.id for m in getattr(resp, "data", []) if getattr(m, "id", None) and "embed" not in m.id.lower()]
        note: str | None = None
        if preset == "lmstudio":
            lms = probe_lms()
            if not models and lms.loaded_models:
                models = list(lms.loaded_models)
            if not models and lms.downloaded_models:
                models = list(lms.downloaded_models)
                note = "LM Studio is ON, but no model is loaded in memory yet. Click Load next to a model."
        return ServerStatus(online=True, provider_preset=preset, models=models or suggested, error=note)
    except AuthenticationError as exc:
        msg = str(exc)
        if preset == "lmstudio":
            msg = (
                "LM Studio has Require Authentication ON (401). Paste your LM Studio API token "
                "(Developer -> Server Settings -> Manage Tokens) or switch Require Authentication OFF."
            )
        return ServerStatus(online=False, provider_preset=preset, models=suggested, auth_required=True, error=msg)
    except (APIConnectionError, APIError, OSError, Exception) as exc:
        err = str(exc)
        auth_err = "401" in err or "unauthorized" in err.lower() or "invalid_api_key" in err.lower()
        return ServerStatus(online=False, provider_preset=preset, models=suggested, auth_required=auth_err, error=err)


def build_messages(
    query: str,
    *,
    retrieved: RetrievedContext | None = None,
    history: list[dict[str, str]] | None = None,
    doc_names: list[str] | None = None,
) -> list[dict[str, str]]:
    if retrieved and retrieved.citations:
        system = (
            "You are SideChat, a crisp AI document assistant inside a side-drawer widget.\n"
            "Rules:\n"
            "1. Answer strictly from the provided Document Excerpts, Book Outline, and Structured Tables.\n"
            "2. Cite facts inline as `[Source N]` matching the source numbers below.\n"
            "3. Combine information cleanly across chapters, rows, columns, and multiple attached documents when asked.\n"
            "4. Keep answers clear, well-formatted with Markdown, and concise. Never fabricate missing numbers or facts."
        )
    elif doc_names:
        system = (
            f"You are SideChat. Attached documents: {', '.join(doc_names)}. "
            "No matching excerpts were found for this question — say so clearly."
        )
    else:
        system = (
            "You are SideChat, a helpful AI document assistant. "
            "Remind the user they can drop or upload a PDF/DOCX/CSV anytime to ask grounded questions."
        )

    messages: list[dict[str, str]] = [{"role": "system", "content": system}]
    if history:
        for turn in history[-8:]:
            if turn.get("role") in ("user", "assistant") and turn.get("content"):
                messages.append({"role": turn["role"], "content": turn["content"]})

    parts: list[str] = []
    if retrieved and retrieved.book_outline:
        parts.append("Book / Document Structure:\n" + "\n".join(f"- {line}" for line in retrieved.book_outline[:24]))
    if retrieved and retrieved.citations:
        src_blocks = [
            f"[Source {c.source_num} | {c.filename} | {c.section_label}]\n{c.snippet[:1500]}"
            for c in retrieved.citations
        ]
        for _, fname, tbl in retrieved.tables[:3]:
            src_blocks.append(f"[Table {tbl.table_id} | {fname} | {tbl.section_label}]\n{tbl.to_markdown(max_rows=20)}")
        parts.append("Document Excerpts:\n" + "\n\n---\n\n".join(src_blocks))
    parts.append(f"Question:\n{query}")
    messages.append({"role": "user", "content": "\n\n".join(parts)})
    return messages


def stream_answer(
    client: OpenAI,
    model: str,
    query: str,
    *,
    retrieved: RetrievedContext | None = None,
    history: list[dict[str, str]] | None = None,
    doc_names: list[str] | None = None,
    temperature: float = 0.2,
) -> Iterator[str]:
    messages = build_messages(query, retrieved=retrieved, history=history, doc_names=doc_names)
    stream = client.chat.completions.create(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=1400,
        stream=True,
    )
    if stream is None:
        raise RuntimeError("Empty stream returned from LLM endpoint. Check that Base URL ends with /v1 and your model is loaded.")
    for chunk in stream:
        choices = getattr(chunk, "choices", None)
        if not choices:
            continue
        delta = getattr(choices[0], "delta", None)
        text = getattr(delta, "content", None) if delta is not None else None
        if text:
            yield text


def split_thinking(text: str) -> tuple[str | None, str]:
    thoughts = _THINK_RE.findall(text)
    cleaned = _THINK_RE.sub("", text).strip()
    if thoughts:
        return "\n\n".join(t.strip() for t in thoughts if t.strip()), cleaned
    return None, text.strip()


def _extract_candidate_sentences(snippet: str) -> list[str]:
    prose_lines: list[str] = []
    for raw_ln in snippet.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith("|") or ln.startswith("_*") or re.match(r"^Table\s+\S+\s+\(", ln):
            continue
        if re.search(r"more rows? omitted", ln, re.IGNORECASE):
            continue
        if re.match(r"^\|?[\s:-]+\|[\s|:-]*$", ln):
            continue
        ln = re.sub(r"^[-*•]+\s*", "", ln).strip()
        if ln:
            prose_lines.append(ln)

    joined = " ".join(prose_lines)
    raw_sents = re.split(r"(?<=[.!?])\s+|\s+\|\s+", joined)
    out: list[str] = []
    seen: set[str] = set()
    for s in raw_sents:
        clean = re.sub(r"\s+", " ", s).strip()
        if len(clean) < 22:
            continue
        key = clean[:80].lower()
        if key not in seen:
            seen.add(key)
            out.append(clean[:320] + ("..." if len(clean) > 320 else ""))
    return out


def _score_text(text: str, q_terms: list[str], exact_codes: set[str], intent: set[str]) -> float:
    low = text.lower()
    score = 0.0
    for term in q_terms:
        if term in low:
            score += 3.5 if len(term) >= 5 else 2.2
    for code in exact_codes:
        if code in low:
            score += 5.5
    if "risk" in intent and any(
        w in low for w in ("risk", "fail", "hold", "exceed", "missing", "issue", "warn", "review", "delay", "gap", "error", "0 ")
    ):
        score += 3.5
    if ("metrics" in intent or "summary" in intent) and re.search(r"(\$|%|\b\d+(?:\.\d+)?\b|Q[1-4])", text):
        score += 2.0
    return score


def _format_table_match(
    tbl: ExtractedTable,
    q_terms: list[str],
    exact_codes: set[str],
    src_num: int | None,
    *,
    want_stats: bool = False,
    q_low: str = "",
) -> str:
    scored_rows: list[tuple[float, list[str]]] = []
    for r in tbl.rows:
        row_txt = " ".join(r).lower()
        sc = sum(3.0 for t in q_terms if t in row_txt) + sum(6.0 for c in exact_codes if c in row_txt)
        scored_rows.append((sc, r))

    matched = [r for sc, r in sorted(scored_rows, key=lambda x: x[0], reverse=True) if sc > 0][:10]
    rows_to_show = matched if matched else tbl.rows[:8]

    # Column projection when the query targets specific named columns (normalize _ / punctuation)
    selected_cols: list[int] = []
    q_subtokens = {tok for tok in re.findall(r"[a-z0-9]+", q_low) if len(tok) >= 2 and tok not in _STOPWORDS}
    if tbl.columns and (q_terms or q_subtokens):
        for idx, col in enumerate(tbl.columns):
            col_low = col.lower()
            col_subtokens = [tok for tok in re.findall(r"[a-z0-9]+", col_low) if len(tok) >= 2 and tok not in _STOPWORDS]
            if (col_low and col_low in q_low) or (col_subtokens and any(tok in q_subtokens for tok in col_subtokens)):
                selected_cols.append(idx)
    projected = len(tbl.columns) >= 3 and bool(selected_cols) and len(selected_cols) < len(tbl.columns)
    if projected:
        if 0 not in selected_cols:
            selected_cols = [0, *selected_cols]
        disp_cols = [tbl.columns[i] for i in selected_cols]
        disp_rows = [[r[i] if i < len(r) else "" for i in selected_cols] for r in rows_to_show]
    else:
        disp_cols = tbl.columns
        disp_rows = rows_to_show

    focused = ExtractedTable(
        table_id=tbl.table_id,
        page_number=tbl.page_number,
        section_label=tbl.section_label,
        columns=disp_cols,
        rows=disp_rows,
    )
    cite_tag = f" [Source {src_num}]" if src_num else ""
    note = f"matching rows ({len(matched)} found)" if matched else f"top {len(rows_to_show)} of {tbl.row_count} rows"
    if projected:
        note += f", {len(disp_cols)}/{len(tbl.columns)} cols"
    parts = [f"**Table `{tbl.table_id}` — {tbl.section_label}** ({note}){cite_tag}\n\n{focused.to_markdown(max_rows=10)}"]

    if want_stats and tbl.rows and tbl.columns:
        raw_stats_rows = matched if len(matched) >= 2 else tbl.rows
        if projected:
            stats_cols = disp_cols
            stats_rows = [[r[i] if i < len(r) else "" for i in selected_cols] for r in raw_stats_rows]
        else:
            stats_cols = tbl.columns
            stats_rows = raw_stats_rows
        df = pd.DataFrame(stats_rows, columns=stats_cols)
        stat_bits: list[str] = []
        for col in df.columns:
            cleaned = (
                df[col].astype(str).str.replace(",", "", regex=False).str.replace("$", "", regex=False).str.replace("%", "", regex=False).str.strip()
            )
            nums = pd.to_numeric(cleaned, errors="coerce").dropna()
            if len(nums) >= 2:
                stat_bits.append(f"`{col}`: sum={nums.sum():,.2f}, avg={nums.mean():,.2f}, min={nums.min():,.2f}, max={nums.max():,.2f}")
        if stat_bits:
            parts.append(f"Numeric summary ({len(stats_rows)} rows): " + " · ".join(stat_bits[:4]))
    return "\n\n".join(parts)


def build_data_reply(
    retrieved: RetrievedContext | None,
    query: str,
    doc_names: list[str] | None = None,
    *,
    zero_text_docs: bool = False,
) -> str:
    """Build an instant, structured data-backed response directly from extracted document text & tables."""
    if not retrieved or not retrieved.citations:
        if doc_names and zero_text_docs:
            return (
                f"**No Embedded Text Layer Found** in `{', '.join(doc_names)}`.\n\n"
                "This appears to be a scanned/image-only PDF where no extractable text or OCR layer was produced. "
                "Try opening **Page View** in the center viewer or re-uploading on a machine with OCR enabled."
            )
        if doc_names:
            return (
                f"**Data Reply (Instant)** — No matching data found in `{', '.join(doc_names)}` for `{query}`.\n\n"
                "Try exact terms, table headers, or switch off **Instant Data** to query your configured AI model."
            )
        return (
            "**Data Reply (Instant)** — Upload or select a PDF, DOCX, CSV, or Markdown file to get instant data-backed answers with page citations."
        )

    raw_tokens = _QUERY_TOKEN_RE.findall(query.lower())
    q_terms = list(dict.fromkeys(t for t in raw_tokens if t not in _STOPWORDS and len(t) > 1))
    exact_codes = {
        tok.lower()
        for tok in _QUERY_TOKEN_RE.findall(query)
        if any(ch.isdigit() for ch in tok) or tok.isupper()
    }
    q_low = query.lower()
    intent: set[str] = set()
    if any(w in q_low for w in ("summary", "summarize", "overview", "takeaway", "key point")):
        intent.add("summary")
    if any(w in q_low for w in ("risk", "issue", "problem", "fail", "caveat", "warning", "hold")):
        intent.add("risk")
    if any(w in q_low for w in ("number", "metric", "table", "cost", "revenue", "price", "rate", "stat", "figure", "sku")):
        intent.add("metrics")
    want_stats = any(
        w in q_low
        for w in ("total", "sum", "average", "avg", "mean", "min", "max", "highest", "lowest", "count", "column", "compare", "stats", "metrics")
    )
    broad_mode = any(
        w in q_low for w in ("whole", "entire", "all ", "book", "combine", "combined", "chapters", "everything", "across", "overview", "summarize", "summary")
    )

    scored_facts: list[tuple[float, int, str]] = []
    seen_facts: set[str] = set()
    page_src_map: dict[tuple[str, int], int] = {}

    for c in retrieved.citations:
        page_src_map.setdefault((c.doc_id, c.page_number), c.source_num)
        for sent in _extract_candidate_sentences(c.snippet):
            norm = sent[:65].lower()
            if norm in seen_facts:
                continue
            seen_facts.add(norm)
            sc = _score_text(sent, q_terms, exact_codes, intent) + c.score * 2.5
            scored_facts.append((sc, c.source_num, sent))

    scored_facts.sort(key=lambda item: item[0], reverse=True)
    max_bullets = 8 if broad_mode else 6
    per_source_cap = 1 if len(retrieved.citations) >= 6 else 2
    top_facts: list[tuple[float, int, str]] = []
    src_counts: dict[int, int] = {}
    overflow_facts: list[tuple[float, int, str]] = []
    for item in scored_facts:
        _, src, _ = item
        if src_counts.get(src, 0) < per_source_cap and len(top_facts) < max_bullets:
            top_facts.append(item)
            src_counts[src] = src_counts.get(src, 0) + 1
        else:
            overflow_facts.append(item)
    if len(top_facts) < min(5, max_bullets):
        for item in overflow_facts:
            if len(top_facts) >= min(5, max_bullets):
                break
            top_facts.append(item)

    sections: list[str] = ["**Data-Based Answer (Instant Local Retrieval)**"]
    if retrieved.book_outline and broad_mode:
        outline_bullets = "\n".join(f"- {item}" for item in retrieved.book_outline[:10])
        sections.append(f"**Book / Document Structure**\n{outline_bullets}")
    if top_facts:
        bullets = "\n".join(f"- {sent} [Source {src}]" for _, src, sent in top_facts)
        sections.append(bullets)
    else:
        fallback_lines = []
        for c in retrieved.citations[:4]:
            preview = re.sub(r"\s+", " ", c.snippet).strip()[:280]
            fallback_lines.append(f"- **{c.section_label}**: {preview}... [Source {c.source_num}]")
        sections.append("\n".join(fallback_lines))

    if retrieved.tables:
        for doc_id, _fname, tbl in retrieved.tables[:3]:
            src_num = page_src_map.get((doc_id, tbl.page_number))
            sections.append(_format_table_match(tbl, q_terms, exact_codes, src_num, want_stats=want_stats, q_low=q_low))

    return "\n\n".join(sections)


build_offline_answer = build_data_reply
