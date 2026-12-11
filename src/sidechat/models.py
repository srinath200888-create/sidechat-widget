"""Data models for SideChat Studio: documents, extracted tables, sessions, and settings."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class TextChunk:
    chunk_id: str
    page_number: int
    section_label: str
    text: str
    has_table: bool = False
    table_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ExtractedTable:
    table_id: str
    page_number: int
    section_label: str
    columns: list[str]
    rows: list[list[str]]

    @property
    def row_count(self) -> int:
        return len(self.rows)

    @property
    def col_count(self) -> int:
        return len(self.columns)

    def to_markdown(self, max_rows: int = 30) -> str:
        if not self.columns:
            return ""
        header = "| " + " | ".join(self.columns) + " |"
        sep = "| " + " | ".join(["---"] * len(self.columns)) + " |"
        lines = [header, sep]
        for row in self.rows[:max_rows]:
            padded = row + [""] * (len(self.columns) - len(row))
            escaped = [
                cell.replace("|", "\\|").replace("\n", " ")
                for cell in padded[: len(self.columns)]
            ]
            lines.append("| " + " | ".join(escaped) + " |")
        if len(self.rows) > max_rows:
            lines.append(f"... ({len(self.rows) - max_rows} more rows omitted)")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class DocumentIndex:
    doc_id: str
    filename: str
    file_ext: str
    file_hash: str
    file_size_bytes: int
    total_pages: int
    page_texts: dict[int, str] = field(default_factory=dict)
    page_labels: dict[int, str] = field(default_factory=dict)
    chunks: list[TextChunk] = field(default_factory=list)
    tables: list[ExtractedTable] = field(default_factory=list)
    toc: list[dict[str, Any]] = field(default_factory=list)
    starter_questions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "filename": self.filename,
            "file_ext": self.file_ext,
            "file_hash": self.file_hash,
            "file_size_bytes": self.file_size_bytes,
            "total_pages": self.total_pages,
            "page_texts": {str(k): v for k, v in self.page_texts.items()},
            "page_labels": {str(k): v for k, v in self.page_labels.items()},
            "chunks": [c.to_dict() for c in self.chunks],
            "tables": [t.to_dict() for t in self.tables],
            "toc": self.toc,
            "starter_questions": self.starter_questions,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "DocumentIndex":
        return cls(
            doc_id=payload["doc_id"],
            filename=payload["filename"],
            file_ext=payload.get("file_ext", ".pdf"),
            file_hash=payload["file_hash"],
            file_size_bytes=int(payload.get("file_size_bytes", 0)),
            total_pages=int(payload["total_pages"]),
            page_texts={int(k): v for k, v in payload.get("page_texts", {}).items()},
            page_labels={int(k): v for k, v in payload.get("page_labels", {}).items()},
            chunks=[
                TextChunk(**{k: v for k, v in c.items() if hasattr(TextChunk, k)})
                for c in payload.get("chunks", [])
            ],
            tables=[
                ExtractedTable(**{k: v for k, v in t.items() if hasattr(ExtractedTable, k)})
                for t in payload.get("tables", [])
            ],
            toc=list(payload.get("toc", [])),
            starter_questions=list(payload.get("starter_questions", [])),
        )


@dataclass(slots=True)
class DocumentMeta:
    doc_id: str
    filename: str
    file_ext: str
    file_hash: str
    file_size_bytes: int
    total_pages: int
    chunk_count: int
    stored_path: str
    index_path: str
    table_count: int = 0
    starter_questions: list[str] = field(default_factory=list)
    owner_id: str = "public"
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ChatCitation:
    source_num: int
    doc_id: str
    filename: str
    file_ext: str
    page_number: int
    section_label: str
    score: float
    snippet: str
    table_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class RetrievedContext:
    query: str
    citations: list[ChatCitation]
    tables: list[tuple[str, str, ExtractedTable]] = field(default_factory=list)
    book_outline: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SessionSummary:
    id: str
    title: str
    doc_ids: list[str] = field(default_factory=list)
    client_id: str = "default"
    updated_at: str = ""
    message_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ChatMessage:
    id: int
    session_id: str
    role: str
    content: str
    thinking: str | None = None
    citations: list[dict[str, Any]] = field(default_factory=list)
    mode: str = "offline"
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ProviderProfile:
    provider_preset: str
    base_url: str
    api_key: str = ""
    chat_model: str = ""

    def to_dict(self, mask_key: bool = False) -> dict[str, Any]:
        data = asdict(self)
        if mask_key:
            raw = self.api_key.strip()
            data["has_api_key"] = bool(raw)
            data["api_key_masked"] = (
                f"{raw[:4]}...{raw[-4:]}" if len(raw) > 10 else ("***" if raw else "")
            )
            data.pop("api_key", None)
        return data


@dataclass(slots=True)
class AppSettings:
    active_mode: str = "online"
    provider_preset: str = "gemini"
    base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    api_key: str = ""
    chat_model: str = "gemini-2.5-flash"
    online_profile: ProviderProfile = field(
        default_factory=lambda: ProviderProfile(
            provider_preset="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            api_key="",
            chat_model="gemini-2.5-flash",
        )
    )
    local_profile: ProviderProfile = field(
        default_factory=lambda: ProviderProfile(
            provider_preset="lmstudio",
            base_url="http://127.0.0.1:1234/v1",
            api_key="",
            chat_model="",
        )
    )
    top_k: int = 5
    temperature: float = 0.2

    def sync_active_profile(self) -> None:
        prof = self.online_profile if self.active_mode == "online" else self.local_profile
        self.provider_preset = prof.provider_preset
        self.base_url = prof.base_url
        self.api_key = prof.api_key
        self.chat_model = prof.chat_model

    def to_dict(self, mask_key: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "active_mode": self.active_mode,
            "provider_preset": self.provider_preset,
            "base_url": self.base_url,
            "chat_model": self.chat_model,
            "online_profile": self.online_profile.to_dict(mask_key=mask_key),
            "local_profile": self.local_profile.to_dict(mask_key=mask_key),
            "top_k": self.top_k,
            "temperature": self.temperature,
        }
        if mask_key:
            raw = self.api_key.strip()
            data["has_api_key"] = bool(raw)
            data["api_key_masked"] = (
                f"{raw[:4]}...{raw[-4:]}" if len(raw) > 10 else ("***" if raw else "")
            )
        else:
            data["api_key"] = self.api_key
        return data

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "AppSettings":
        online_raw = payload.get("online_profile")
        local_raw = payload.get("local_profile")
        online_prof = (
            ProviderProfile(**{k: v for k, v in online_raw.items() if hasattr(ProviderProfile, k)})
            if isinstance(online_raw, dict)
            else ProviderProfile(
                provider_preset="gemini",
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                api_key="",
                chat_model="gemini-2.5-flash",
            )
        )
        local_prof = (
            ProviderProfile(**{k: v for k, v in local_raw.items() if hasattr(ProviderProfile, k)})
            if isinstance(local_raw, dict)
            else ProviderProfile(
                provider_preset="lmstudio",
                base_url="http://127.0.0.1:1234/v1",
                api_key="",
                chat_model="",
            )
        )
        if local_prof.provider_preset == "lmstudio" and local_prof.api_key.strip() == "lm-studio":
            local_prof.api_key = ""

        mode = payload.get("active_mode", "online")
        if mode not in ("online", "local", "offline"):
            mode = "online"

        inst = cls(
            active_mode=mode,
            online_profile=online_prof,
            local_profile=local_prof,
            top_k=int(payload.get("top_k", 5)),
            temperature=float(payload.get("temperature", 0.2)),
        )
        inst.sync_active_profile()
        return inst
