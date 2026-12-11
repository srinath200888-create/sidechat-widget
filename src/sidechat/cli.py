"""Console script CLI entrypoint for SideChat Studio (`sidechat`)."""

from __future__ import annotations

import argparse
import os
import threading
import webbrowser

import uvicorn
from dotenv import load_dotenv


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="SideChat Studio — Center PDF Viewer & Side Chatbot")
    parser.add_argument("--host", default=os.getenv("SIDECHAT_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("SIDECHAT_PORT", "8000")))
    parser.add_argument("--workers", type=int, default=int(os.getenv("SIDECHAT_WORKERS", "1")))
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser window automatically")
    args = parser.parse_args()

    url = f"http://{args.host}:{args.port}"
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    print(f"SideChat Studio live at {url}  (workers={args.workers}, embed script: {url}/widget.js)")
    uvicorn.run(
        "sidechat.app:app",
        host=args.host,
        port=args.port,
        workers=max(1, args.workers),
        proxy_headers=True,
        reload=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
