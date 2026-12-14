"""The import's requests name their client (2026-12-13; found at Northwind's cutover, 2026-12-12).

Cloudflare's bot rules in front of the GPU node refuse Python's own User-Agent ("Python-urllib/3.x") with a
403, error 1010, so every import had to pass `--header-env User-Agent:...`. The Embedder now sends
`az-core-vector-import/<version>` on every request; a `--header-env User-Agent` still wins.

FIX cases fail on the code before (the request said Python-urllib); CONTROL cases hold on both. These talk to
the Embedder alone, so they run without the Postgres the module's other tests need.
"""
import http.server
import json
import threading

import pytest

import az_core
from az_core import vector_import as vi


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body):
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.server.seen.append(self.headers.get("User-Agent"))
        self._send({"version": "0.40.19"})

    def do_POST(self):
        self.server.seen.append(self.headers.get("User-Agent"))
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self._send({"model": body["model"], "embeddings": [[0.5, 0.5] for _ in body["input"]]})


@pytest.fixture
def base():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.seen = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _url(srv):
    return f"http://127.0.0.1:{srv.server_address[1]}"


def test_fix_every_request_names_the_import_and_its_version(base):
    e = vi.Embedder(_url(base), "nomic-embed-text", retries=0)
    assert e.version() == "0.40.19"
    assert e.embed(["one", "two"]) == [[0.5, 0.5], [0.5, 0.5]]
    assert base.seen == [f"az-core-vector-import/{az_core.__version__}"] * 2


def test_fix_never_python_urllib(base):
    vi.Embedder(_url(base), "nomic-embed-text", retries=0).embed(["one"])
    assert not any("Python-urllib" in (ua or "") for ua in base.seen)


def test_control_a_user_agent_from_the_environment_still_wins(base):
    headers = vi.headers_from_env(["User-Agent:IMPORT_UA"], {"IMPORT_UA": "operator-named/1"})
    e = vi.Embedder(_url(base), "nomic-embed-text", retries=0, headers=headers)
    e.version()
    e.embed(["one"])
    assert base.seen == ["operator-named/1"] * 2


def test_fix_another_header_does_not_drop_the_name(base):
    srv = base
    e = vi.Embedder(_url(srv), "nomic-embed-text", retries=0, headers={"X-Key": "v"})
    e.embed(["one"])
    assert srv.seen == [vi.USER_AGENT]
