"""LLM client supporting Online APIs (OpenRouter, Gemini, Groq, OpenAI) and Local (LM Studio, Ollama)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any, Iterator

from openai import APIConnectionError, APIError, AuthenticationError, OpenAI

from sidechat.models import AppSettings, RetrievedContext

_THINK_RE = re.compile(r"<think>([\s\S]*?)</think>", re.IGNORECASE)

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


def create_client(base_url: str, api_key: str = "", timeout: float = 90.0, max_retries: int = 1) -> OpenAI:
    clean_url = base_url if base_url.endswith("/openai/") else base_url.rstrip("/")
    return OpenAI(
        base_url=clean_url,
        api_key=api_key.strip() or "not-needed",
        timeout=timeout,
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
            "1. Answer strictly from the provided Document Excerpts and Structured Tables.\n"
            "2. Cite facts inline as `[Source N]` matching the source numbers below.\n"
            "3. Keep answers clear, well-formatted with Markdown, and concise.\n"
            "4. Never fabricate missing numbers or facts."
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
    if retrieved and retrieved.citations:
        src_blocks = [
            f"[Source {c.source_num} | {c.filename} | {c.section_label}]\n{c.snippet}"
            for c in retrieved.citations
        ]
        for _, fname, tbl in retrieved.tables[:2]:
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
    for chunk in stream:
        if not getattr(chunk, "choices", None):
            continue
        text = getattr(chunk.choices[0].delta, "content", None)
        if text:
            yield text


def split_thinking(text: str) -> tuple[str | None, str]:
    thoughts = _THINK_RE.findall(text)
    cleaned = _THINK_RE.sub("", text).strip()
    if thoughts:
        return "\n\n".join(t.strip() for t in thoughts if t.strip()), cleaned
    return None, text.strip()


def build_offline_answer(retrieved: RetrievedContext | None, query: str, doc_names: list[str] | None = None) -> str:
    if not retrieved or not retrieved.citations:
        if doc_names:
            return (
                f"**Offline Search** — No direct keyword matches in `{', '.join(doc_names)}` for `{query}`.\n\n"
                "Try exact terms or connect an **Online API** (OpenRouter/Gemini/Groq) or **LM Studio** in Settings."
            )
        return (
            "**Offline Mode** — Upload a PDF, DOCX, CSV, or Markdown file to search & inspect pages, "
            "or open **Settings** to connect **OpenRouter / Gemini / Groq / LM Studio**."
        )

    lines = ["**Top Matching Document Excerpts:**\n"]
    for c in retrieved.citations[:4]:
        preview = c.snippet[:340].strip().replace("\n", " ")
        if len(c.snippet) > 340:
            preview += "..."
        lines.append(f"- **[Source {c.source_num}] {c.filename} · {c.section_label}**\n  > {preview}")
    return "\n".join(lines)
