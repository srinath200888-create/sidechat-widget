# SideChat Studio & Embeddable AI Side Widget

<p align="left">
  <a href="https://github.com/srinath200888-create/sidechat-widget/actions/workflows/ci.yml"><img src="https://github.com/srinath200888-create/sidechat-widget/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/Widget-Shadow%20DOM-2563EB" alt="Shadow DOM" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License" /></a>
</p>

**SideChat Studio** pairs a centered, interactive **PDF & Document Viewer** with an embeddable, Shadow-DOM isolated **SideChat AI drawer**. Upload PDFs, DOCX, CSV, or Markdown files, inspect structured tables and page outlines, ask grounded questions via **Online APIs** (OpenRouter, Gemini, Groq, OpenAI) or **Local models** (LM Studio, Ollama), or run completely **Offline** with hybrid BM25 + TF-IDF retrieval — then click any `[Source N]` citation to jump straight to the exact PDF page.

![SideChat Studio Preview](docs/preview.png)

---

## Key Features

### Center Document Studio (`widget/index.html`)
- **High-DPI Page Renderer**: Render PDF pages directly in the center workspace with responsive fit-width scaling, zoom (`60%`–`180%`), keyboard pagination (`←` / `→`), and `Page View` / `Text View` toggle.
- **Outline & In-Document Search**: Auto-extracted page/section outline with word and table counts, plus instant keyword search with highlighted jump-to-page cards.
- **Structured Table Extraction**: Automatically extracts tables from PDFs (`PyMuPDF find_tables`), DOCX documents, and CSVs — searchable inside the **Tables** tab and downloadable as individual **CSV / JSON** files or a combined **ZIP** archive.
- **Interactive Embed Configurator**: Customize dock side, light/dark theme, launcher title, accent color, and auto-open state and copy a drop-in `<script>` tag.

### Embeddable SideChat Drawer (`widget/widget.js`)
- **Zero-Bleed Shadow DOM**: Drops onto any external HTML, React, Vite, or Next.js site in one `<script>` line with full CORS support and isolated styling.
- **Dual Connection Profiles + Offline Mode**:
  - **Online API**: Built-in presets for **OpenRouter** (`openrouter/free`, `nvidia/nemotron-3.5-lightning:free`, `google/gemma-4-26b-a4b-it:free`, `google/gemma-4-31b-it:free`), **Google Gemini**, **Groq Cloud**, **OpenAI**, and any OpenAI-compatible endpoint.
  - **Local LLM**: **LM Studio** (with `lms` CLI detection, start/load controls, downloaded model discovery, and LM Studio 0.4+ API token support) and **Ollama**.
  - **Offline Search**: Keyword + TF-IDF passage and table search with clickable citations and zero external model calls.
- **Production Chat UX**: Multi-session SQLite thread history (create, switch, inline rename, delete, export `.md`), collapsible `<think>` reasoning blocks, **Tables 1st** retrieval mode, quick prompt chips, and per-turn **Copy** / **Retry** actions.

---

## Architecture

```mermaid
flowchart LR
    A["External Site / Center Studio<br/>(widget/index.html)"] <-->|CustomEvents + JS API| B["Shadow-DOM Drawer<br/>(widget/widget.js)"]
    B -->|REST + SSE /api/chat| C["FastAPI Backend<br/>(sidechat.app)"]
    C --> D["Hybrid RAG & Tables<br/>(PyMuPDF + BM25/TF-IDF)"]
    C --> E["SQLite Store<br/>(Sessions · Docs · Settings)"]
    C --> F["LLM Providers<br/>OpenRouter · Gemini · Groq<br/>LM Studio · Ollama · Offline"]
```

---

## Quick Start

### 1. Local Python Setup

```bash
git clone https://github.com/srinath200888-create/sidechat-widget.git
cd sidechat-widget
pip install -e .
```

Start **SideChat Studio**:

```bash
# Via CLI entrypoint (or double-click start.bat on Windows)
sidechat --host 127.0.0.1 --port 8000

# Or run directly from source
python run.py
```

Open `http://127.0.0.1:8000` in your browser and click **Load Sample 24-Page PDF** (or drag and drop your own files) to try it immediately.

### 2. Docker & Docker Compose

```bash
cp .env.example .env   # Optional: configure default API provider/key
docker compose up --build -d
```

- Web UI & API: `http://localhost:8000`
- Healthcheck: `GET /api/health`
- Persistent data volume: `./data -> /app/data`

---

## Embed on Any Website (1 Line)

Paste this tag before `</body>` on any HTML, React, Vite, or Next.js page (see [`examples/embed-demo.html`](examples/embed-demo.html)):

```html
<script
  src="http://127.0.0.1:8000/widget.js"
  data-api-base="http://127.0.0.1:8000"
  data-side="right"
  data-theme="light"
  data-title="SideChat"
  data-accent="#2563EB"
  data-open="false"
></script>
```

### JavaScript & CustomEvent API

- **Imperative API**: `window.SideChatWidget.open()`, `.close()`, `.toggle()`, `.refreshDocs()`, `.setSide("left" | "right")`, `.setTheme("light" | "dark")`
- **Host Sync Events** (dispatched on `window`):
  - `sidechat:drawer-toggled` — `{ open, side, wide }`
  - `sidechat:documents-changed` — `{ documents, latest }`
  - `sidechat:open-source` *(cancelable)* — `{ docId, page, snippet }` (call `e.preventDefault()` to handle citation jumps inside your own viewer)
  - `sidechat:theme-changed` — `{ theme }`

---

## Configuration (`.env`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `SIDECHAT_MODE` | `online` | Initial mode (`online`, `local`, or `offline`) |
| `SIDECHAT_PROVIDER` | `gemini` | Provider preset (`openrouter`, `gemini`, `groq`, `openai`, `lmstudio`, `ollama`, `custom`) |
| `SIDECHAT_BASE_URL` | Provider URL | OpenAI-compatible base URL |
| `SIDECHAT_API_KEY` | `""` | Optional startup API key |
| `SIDECHAT_MODEL` | `gemini-2.5-flash` | Default chat model slug |
| `SIDECHAT_HOST` | `127.0.0.1` | Bind host (`0.0.0.0` in Docker) |
| `SIDECHAT_PORT` | `8000` | HTTP port |
| `SIDECHAT_MAX_UPLOAD_MB` | `50` | Maximum uploaded file size in MB |
| `SIDECHAT_CORS_ORIGINS` | `*` | Allowed CORS origins (`*` or comma-separated origins) |

---

## Project Structure

```text
sidechat-widget/
├── .github/workflows/ci.yml   # GitHub Actions pytest CI (Python 3.11 & 3.12)
├── docs/preview.png           # Studio screenshot
├── examples/embed-demo.html   # Standalone third-party site embed example
├── sample_docs/               # 24-page synthetic operations PDF for instant demo
├── src/sidechat/
│   ├── app.py                 # FastAPI app, REST endpoints & SSE chat stream
│   ├── cli.py                 # Console CLI entrypoint (`sidechat`)
│   ├── llm.py                 # Provider presets, OpenAI SDK client, LM Studio CLI & <think> parser
│   ├── models.py              # Dataclasses & settings serialization
│   ├── pdf_rag.py             # PyMuPDF/DOCX/CSV parser, table extraction & HybridRetriever
│   └── store.py               # SQLite store with forward schema migration
├── tests/test_sidechat.py     # Automated API, RAG, migration, export & upload-limit tests
├── widget/
│   ├── index.html             # SideChat Studio center PDF workspace
│   └── widget.js              # Embeddable Shadow-DOM chatbot widget
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── run.py
└── start.bat
```

---

## Running Tests

```bash
pip install -e ".[dev]"
pytest -v
```

---

## License

Licensed under the [MIT License](LICENSE).
