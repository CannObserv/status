"""A co-status on loopback, for the check-in tests (#220).

A real HTTP server, not respx: what it records is the request
that went out, so a wrong method, header or body fails here as it would there.
"""

import http.server
import json
import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class Checkin:
    """One request as it arrived."""

    path: str
    key: str | None
    body: dict


class FakeStatus:
    """Answers every POST with ``code`` and keeps what arrived."""

    def __init__(self) -> None:
        self.code = 202
        self.detail: str | None = None
        self.location: str | None = None
        self.received: list[Checkin] = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler's spelling
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake._record(self.path, self.headers.get("X-API-Key"), raw)
                self._answer()

            def do_GET(self) -> None:  # noqa: N802 — a followed redirect arrives as a GET
                fake._record(self.path, self.headers.get("X-API-Key"), b"{}")
                self._answer()

            def _answer(self) -> None:
                body = b"" if fake.detail is None else json.dumps({"detail": fake.detail}).encode()
                self.send_response(fake.code)
                if fake.location is not None:
                    self.send_header("Location", fake.location)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                """Silence the default stderr access log."""

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(
            target=self._server.serve_forever, args=(0.05,), daemon=True
        )
        self._thread.start()

    def _record(self, path: str, key: str | None, raw: bytes) -> None:
        self.received.append(Checkin(path=path, key=key, body=json.loads(raw)))

    def close(self) -> None:
        """Stop serving and free the port."""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
