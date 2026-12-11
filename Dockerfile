FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SIDECHAT_HOST=0.0.0.0 \
    SIDECHAT_PORT=8000 \
    SIDECHAT_WORKERS=4 \
    SIDECHAT_DATA_DIR=/app/data

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY widget ./widget
COPY sample_docs ./sample_docs

RUN pip install --no-cache-dir ".[postgres]" && mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"

CMD ["sh", "-c", "exec uvicorn sidechat.app:app --host 0.0.0.0 --port 8000 --workers ${SIDECHAT_WORKERS:-4} --proxy-headers"]
