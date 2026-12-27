"""Lightweight stdlib HTTP JSON API for aggregate privacy-preserving queries."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .query import execute_cohort_query, get_database_stats, research_question_spec


def make_handler(db_path: Path):
    class ClinicalAPIHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send_json(200, {"status": "ok"})
            elif self.path == "/stats":
                self._send_json(200, get_database_stats(db_path))
            elif self.path == "/research-question":
                session_id = self.headers.get("X-Session-Id", "api-default")
                result = execute_cohort_query(db_path, research_question_spec(), session_id=session_id)
                self._send_json(200, result)
            else:
                self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            if self.path != "/query":
                self._send_json(404, {"error": "Not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 65_536:
                    self._send_json(400, {"error": "Invalid request body size"})
                    return
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    self._send_json(400, {"error": "JSON body must be an object"})
                    return
                session_id = self.headers.get("X-Session-Id", str(payload.pop("session_id", "api-default")))
                result = execute_cohort_query(db_path, payload, session_id=session_id)
                self._send_json(200, result)
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": str(exc)})

        def log_message(self, format: str, *args: Any) -> None:
            # Keep server output minimal and avoid logging raw query payloads.
            return

    return ClinicalAPIHandler


def serve_api(db_path: str | Path, host: str = "127.0.0.1", port: int = 8080) -> None:
    """Start the HTTP JSON query API server."""
    resolved = Path(db_path).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Database not found: {resolved}")
    server = ThreadingHTTPServer((host, port), make_handler(resolved))
    print(f"Serving Mini Clinical Data Platform API on http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
