import json
import os
import re
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg

KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_BODY_BYTES = 64 * 1024
SCHEMA_LOCK_ID = 731942108


def database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is required")
    return url


def connect() -> psycopg.Connection:
    return psycopg.connect(database_url(), connect_timeout=3)


def init_schema() -> None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK_ID,))
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sample_values (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        conn.commit()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        sys.stdout.write(f"{self.address_string()} - {format % args}\n")
        sys.stdout.flush()

    def write_json(self, status: int, body: dict) -> None:
        raw = (json.dumps(body) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self.write_json(
                200,
                {
                    "app": "deploydone-python-test",
                    "endpoints": ["/healthz", "/readyz", "/values/{key}"],
                },
            )
            return
        if path == "/healthz":
            self.write_json(200, {"status": "ok"})
            return
        if path == "/readyz":
            try:
                with connect() as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1")
                self.write_json(200, {"status": "ready"})
            except Exception:
                self.write_json(503, {"error": "database unavailable"})
            return
        if path.startswith("/values/"):
            key = path[len("/values/") :]
            if not KEY_PATTERN.match(key):
                self.write_json(400, {"error": "invalid key"})
                return
            try:
                with connect() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT value FROM sample_values WHERE key = %s", (key,)
                        )
                        row = cur.fetchone()
                if row is None:
                    self.write_json(404, {"error": "not found"})
                    return
                self.write_json(200, {"value": row[0]})
            except Exception:
                self.write_json(503, {"error": "database unavailable"})
            return
        self.write_json(404, {"error": "not found"})

    def do_PUT(self) -> None:
        path = self.path.split("?", 1)[0]
        if not path.startswith("/values/"):
            self.write_json(404, {"error": "not found"})
            return
        key = path[len("/values/") :]
        if not KEY_PATTERN.match(key):
            self.write_json(400, {"error": "invalid key"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.write_json(400, {"error": "invalid content length"})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self.write_json(413, {"error": "request body too large"})
            return
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            self.write_json(400, {"error": "invalid json"})
            return
        if not isinstance(parsed, dict) or not isinstance(parsed.get("value"), str):
            self.write_json(400, {"error": "value string is required"})
            return
        value = parsed["value"]
        if "\x00" in value:
            self.write_json(400, {"error": "null bytes are not allowed"})
            return
        try:
            with connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO sample_values (key, value, updated_at)
                        VALUES (%s, %s, NOW())
                        ON CONFLICT (key) DO UPDATE
                        SET value = EXCLUDED.value, updated_at = NOW()
                        """,
                        (key, value),
                    )
                conn.commit()
            self.write_json(200, {"value": value})
        except Exception:
            self.write_json(503, {"error": "database unavailable"})


def main() -> None:
    init_schema()
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)

    def handle_signal(_signum: int, _frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    sys.stdout.write(f"deploydone-python listening on port {port}\n")
    sys.stdout.flush()
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
