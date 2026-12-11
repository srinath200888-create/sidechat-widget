# SideChat Studio — Deployment & Operations Guide

Deployment, configuration, and integration reference for **SideChat Studio & Embeddable Widget** (`v1.1.0`).

---

## 1. System Overview & Architecture

SideChat Studio consists of a **FastAPI** backend (`sidechat.app`), a standalone document studio frontend (`widget/index.html`), and an embeddable **Shadow-DOM** chat widget (`widget/widget.js`).

```text
Browser / Host Page (widget/index.html or external site + widget/widget.js)
        |
        |  HTTPS / REST + Server-Sent Events (/api/chat)
        |  Headers: X-SideChat-Client, optional X-Admin-Key
        v
FastAPI + Uvicorn (sidechat.app)
  ├── Document & Table Engine (sidechat/pdf_rag.py)
  │     ├── Column-ordered PDF text extraction (1-, 2-, and 3-column layouts)
  │     ├── Bordered & borderless table extraction (chunked up to 1,000 rows)
  │     ├── PDF outline (TOC) extraction & page rendering (PNG)
  │     ├── Windows WinRT OCR / Tesseract fallback for image-only scans
  │     └── Hybrid TF-IDF + exact-ID retrieval (HybridRetriever)
  ├── Persistence & Failover (sidechat/store.py)
  │     ├── Single-node default: SQLite (WAL mode + FTS5)
  │     └── Multi-worker production: PostgreSQL (psycopg_pool + GIN + DB blobs)
  ├── Tiered In-Memory Cache (sidechat/cache.py)
  │     └── Bounded LRU/TTL caches: retrievers (64), answers (1024), outlines (128), PNGs (160)
  └── Inference Backends (sidechat/llm.py)
        ├── Instant Data (local deterministic retrieval & table summaries)
        ├── Local LLM (LM Studio, Ollama)
        └── Online API (OpenRouter, Google Gemini, Groq, OpenAI, Custom OpenAI)
```

---

## 2. Requirements

- **Python**: `3.11` or higher (`>=3.11`).
- **Core Dependencies** (installed via `pyproject.toml`): `fastapi`, `uvicorn`, `python-multipart`, `pymupdf`, `python-docx`, `pandas`, `scikit-learn`, `openai`, `python-dotenv`, `httpx`.
- **Optional Production Dependencies**: `psycopg[binary]` and `psycopg-pool` (installed via `.[postgres]`).
- **OCR Support for Scanned PDFs**:
  - Windows 10/11: Uses built-in `Windows.Media.Ocr` natively (`SIDECHAT_MAX_OCR_PAGES=300`).
  - Linux / Docker: Install `tesseract-ocr` in the container/host if OCR on image-only scans is required.

---

## 3. Local Development Deployment

### One-Command Setup (Any Laptop)

To clone, create an isolated `.venv`, install all dependencies, copy `.env.example` to `.env`, and launch SideChat Studio in one step:

**Windows (PowerShell):**

```powershell
irm https://raw.githubusercontent.com/srinath200888-create/sidechat-widget/main/setup.ps1 | iex
```

**macOS / Linux:**

```bash
curl -fsSL https://raw.githubusercontent.com/srinath200888-create/sidechat-widget/main/setup.sh | bash
```

### Manual Install and Run from Source

```bash
git clone https://github.com/srinath200888-create/sidechat-widget.git
cd sidechat-widget
pip install -e .
```

Start the server using any of the supported entry points:

```bash
# 1. CLI entrypoint (opens default browser automatically)
sidechat --host 127.0.0.1 --port 8000

# 2. Direct Python launcher (headless / server mode)
python run.py --no-browser

# 3. Windows batch launcher
start.bat
```

Open `http://127.0.0.1:8000` in your browser. By default, uploaded documents, parsed JSON indexes, session history, and provider profiles persist in `data/sidechat.db` (SQLite WAL + FTS5).

### Inference Modes

| Mode | Configuration | Behavior |
| :--- | :--- | :--- |
| **Instant Data** | Toggle `Instant Data` in the chat bar (`data_only: true`) or set `SIDECHAT_MODE=offline` | Deterministic local answers from extracted sentences, projected table columns, and numeric summaries (`sum`, `avg`, `min`, `max`). No external API or GPU required. |
| **Online API** | Set `SIDECHAT_PROVIDER`, `SIDECHAT_MODEL`, and `SIDECHAT_API_KEY` via `.env` or the UI Settings panel | Streams responses over SSE via OpenAI-compatible endpoints (`openrouter`, `gemini`, `groq`, `openai`, `custom`). |
| **Local LLM** | Run **LM Studio** (`http://127.0.0.1:1234/v1`) or **Ollama** (`http://127.0.0.1:11434/v1`) | Automatically normalizes `/v1` base URLs, probes local status, and supports LM Studio `lms` CLI and API authentication tokens. |

---

## 4. Production Deployment (Central Server)

For multi-user environments or multi-worker deployments behind a reverse proxy, run SideChat Studio with **Docker Compose** and **PostgreSQL 16**.

### Quick Launch with Docker Compose

1. Create and configure `.env`:

```bash
cp .env.example .env
```

Set strong production values in `.env`:
- `POSTGRES_PASSWORD`: Strong database password.
- `SIDECHAT_ADMIN_KEY`: Secret key enabling Central Mode (locks provider settings and shared knowledge base uploads/deletes to admins).
- `SIDECHAT_CORS_ORIGINS`: Comma-separated list of authorized frontend origins.

2. Build and start services:

```bash
docker compose up --build -d
```

3. Verify container health:

```bash
docker compose ps
curl -s http://127.0.0.1:8000/api/health
```

The included `Dockerfile` uses `python:3.12-slim`, installs `".[postgres]"`, mounts `./data:/app/data`, configures a 30-second `HEALTHCHECK`, and starts Uvicorn with `--workers ${SIDECHAT_WORKERS:-4} --proxy-headers`.

### Multi-Worker & Security Architecture

- **PostgreSQL Connection Pooling & GIN Search**: Setting `SIDECHAT_DATABASE_URL` switches storage from SQLite to `psycopg_pool` with `GIN` `tsvector` full-text search.
- **Database Blob Failover**: Documents `<= 25 MB` replicate their raw bytes and JSON indexes into PostgreSQL so any Uvicorn worker can serve cache misses without sticky sessions.
- **Central Mode Isolation**: When `SIDECHAT_ADMIN_KEY` is configured:
  - Provider keys, settings mutations, and shared document deletions require `X-Admin-Key` (or `Authorization: Bearer <key>`).
  - Visitor chat threads are isolated per browser via `X-SideChat-Client` (falling back to hashed client IP in Central Mode).
  - Setting `SIDECHAT_ALLOW_PUBLIC_UPLOADS=true` lets visitors upload private documents scoped only to their own client ID.
- **Rate Limiting & Compression**: Per-client token buckets default to `120` chat requests/min and `30` upload requests/min (`HTTP 429` with `Retry-After`). Responses `>= 1000` bytes use GZip compression.

### Reverse Proxy Configuration (Nginx)

Because `/api/chat` streams responses using Server-Sent Events (SSE), proxy response buffering must be disabled:

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

    # Required for real-time SSE token streaming
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 300s;

    # Match SIDECHAT_MAX_UPLOAD_MB (default 250)
    client_max_body_size 250M;
}
```

---

## 5. Embedding the Widget on External Websites

Add a single `<script>` tag before `</body>` on any HTML, React, Next.js, Vite, or static documentation page (see `examples/embed-demo.html`):

```html
<script
  src="https://your-sidechat-host/widget.js"
  data-api-base="https://your-sidechat-host"
  data-side="right"
  data-theme="light"
  data-instant-data="false"
  data-title="Docs Assistant"
  data-accent="#2563EB"
  data-open="false"
></script>
```

### Script Attributes (`widget/widget.js`)

| Attribute | Default | Description |
| :--- | :--- | :--- |
| `data-api-base` | Script origin | Backend SideChat Studio server URL |
| `data-side` | `"right"` | Drawer dock position (`"left"` or `"right"`) |
| `data-theme` | `"light"` | Color theme (`"light"` or `"dark"`) |
| `data-title` | `"SideChat Studio"` | Launcher and drawer header title |
| `data-accent` | `"#2563EB"` | Primary accent hex color |
| `data-open` | `"false"` | Whether the drawer opens automatically on load |
| `data-instant-data` | `"false"` | Start with `Instant Data` mode active |

### JavaScript API & Host Events

```javascript
// Imperative controls
window.SideChatWidget.open();
window.SideChatWidget.close();
window.SideChatWidget.toggle();
window.SideChatWidget.refreshDocs();
window.SideChatWidget.setSide("left");
window.SideChatWidget.setTheme("dark");

// Intercept citation clicks to route into a host document viewer
window.addEventListener("sidechat:open-source", (e) => {
  e.preventDefault();
  const { docId, page, snippet } = e.detail;
  openHostViewer(docId, page);
});
```

Additional window events: `sidechat:drawer-toggled`, `sidechat:documents-changed`, and `sidechat:theme-changed`.

---

## 6. Configuration & API Reference

### Environment Variables (`.env`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `SIDECHAT_MODE` | `online` | Startup mode (`online`, `local`, or `offline`) |
| `SIDECHAT_PROVIDER` | `gemini` | Provider preset (`openrouter`, `gemini`, `groq`, `openai`, `lmstudio`, `ollama`, `custom`) |
| `SIDECHAT_BASE_URL` | Preset URL | OpenAI-compatible base endpoint URL |
| `SIDECHAT_API_KEY` | `""` | Startup API key (masked when returned by `/api/health`) |
| `SIDECHAT_MODEL` | `gemini-2.5-flash` | Default chat model identifier (e.g., `openrouter/free`) |
| `SIDECHAT_HOST` | `127.0.0.1` | Bind address (`0.0.0.0` inside Docker) |
| `SIDECHAT_PORT` | `8000` | Listening HTTP port |
| `SIDECHAT_WORKERS` | `1` (`4` in Docker) | Uvicorn worker process count (use PostgreSQL when `> 1`) |
| `SIDECHAT_DATA_DIR` | `./data` | Directory for SQLite database, uploads, and parsed JSON indexes |
| `SIDECHAT_DATABASE_URL` | `""` | PostgreSQL connection URL (uses SQLite WAL + FTS5 when empty) |
| `SIDECHAT_ADMIN_KEY` | `""` | Admin secret enabling Central Mode |
| `SIDECHAT_ALLOW_PUBLIC_UPLOADS` | `false` | Permit visitor uploads scoped to `X-SideChat-Client` |
| `SIDECHAT_RATE_LIMIT_RPM` | `120` | Chat requests per minute per visitor (`0` disables) |
| `SIDECHAT_UPLOAD_RATE_LIMIT_RPM` | `30` | Upload requests per minute per visitor |
| `SIDECHAT_MAX_UPLOAD_MB` | `250` | Maximum single upload file size in MB |
| `SIDECHAT_MAX_OCR_PAGES` | `300` | Maximum sparse/scanned PDF pages processed with OCR |
| `SIDECHAT_CORS_ORIGINS` | `*` | Allowed CORS origins (`*` or comma-separated URLs) |

### Core Endpoints

| Method & Path | Purpose |
| :--- | :--- |
| `GET /api/health` | System status, DB backend, cache statistics, LLM/LM Studio state, documents, and sessions |
| `POST /api/documents/upload` | Upload PDF, DOCX, CSV, TXT, or MD file for parsing, table extraction, and indexing |
| `GET /api/documents/{doc_id}/outline` | Return native PDF `toc`, section labels, word counts, and table counts per page |
| `GET /api/documents/{doc_id}/tables` | Return extracted tables with summaries; export via `/tables/{table_id}/export` or `/tables/export-zip` |
| `POST /api/chat` | Stream SSE chat responses (`meta`, `token`, `done`) with `data_only` and `tables_first` flags |
| `GET /api/sessions/{session_id}/export` | Download full conversation transcript and citations as Markdown (`.md`) |

---

## 7. Verification & Troubleshooting

### Running Automated Tests

```bash
pip install -e ".[dev]"
python -m pytest -v
```

### Troubleshooting

| Symptom | Cause | Resolution |
| :--- | :--- | :--- |
| Chat stream pauses and arrives in one block | Reverse proxy response buffering | Set `proxy_buffering off;` and `proxy_cache off;` in Nginx (the backend already sends `X-Accel-Buffering: no`). |
| Previously uploaded PDF reports `table_count: 0` | Indexed before column-order and borderless table updates | Delete the document in the UI and re-upload it to trigger fresh indexing. |
| Intermittent `404` on multi-worker Docker containers | Multiple workers running on local SQLite instead of PostgreSQL | Configure `SIDECHAT_DATABASE_URL` so Postgres DB blob failover shares documents across workers, or set `SIDECHAT_WORKERS=1` for SQLite. |
| LM Studio shows offline on port `1234` | Local server not running or authentication enabled | Enable LM Studio Local Server; if auth is required in LM Studio 0.4+, paste the API token in SideChat Settings. |
| Image-only PDF extracts no text on Linux | `tesseract` CLI not installed | Install `tesseract-ocr` on Linux/Docker (Windows hosts use WinRT OCR natively). |
