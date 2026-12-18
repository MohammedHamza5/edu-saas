"""Worker entrypoint running the qb_jobs polling loop alongside an HTTP health & wake server."""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_WAKE_EVENT = threading.Event()


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        _WAKE_EVENT.set()
        payload = json.dumps({"status": "ok", "service": "edsentre-qbank-worker"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        self.do_GET()

    def log_message(self, format: str, *args: object) -> None:
        return


def _start_health_server() -> ThreadingHTTPServer | None:
    port_str = os.environ.get("PORT", "").strip()
    if not port_str:
        return None
    port = int(port_str)
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


if __name__ == "__main__":
    _start_health_server()
    from services.worker.runner import main

    main()
