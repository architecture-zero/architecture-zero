"""The embed-and-import half of moving a store (az_core.vector_import,
2026-12-01), against a real Postgres with pgvector and a stand-in embedding
server spoken to over real HTTP.

The stand-in answers Ollama's two calls: GET /api/version, and POST
/api/embed with a vector per text, made from the text's sha256 so it is the
same every time and differs per text. It can lowercase what it is sent (as
Ollama 0.30.0 began doing for nomic-embed-text), answer with failures, stop
answering after a number of calls, or redirect.

The database is the one test_vector_store.py uses (its docstring says how to
start one); CI sets AZ_TEST_REQUIRE_VECTOR_DB=1 so a missing one FAILS.

FIX: every test fails on the code before it (no such module)."""

import hashlib
import http.server
import io
import json
import os
import threading

import pytest

np = pytest.importorskip("numpy")
psycopg = pytest.importorskip("psycopg")

from az_core import embedder_stamp as es  # noqa: E402
from az_core import vector_import as vi  # noqa: E402
from az_core import vector_store as vs  # noqa: E402
from az_core.vector_export import _line  # noqa: E402

DSN = os.getenv("AZ_TEST_VECTOR_DATABASE_URL", "")
PASSWORD = os.getenv("AZ_TEST_VECTOR_DB_PASSWORD") or ""
if not DSN:
    if os.getenv("AZ_TEST_REQUIRE_VECTOR_DB") == "1":
        raise RuntimeError("AZ_TEST_REQUIRE_VECTOR_DB=1 and no AZ_TEST_VECTOR_DATABASE_URL")
    pytest.skip("no AZ_TEST_VECTOR_DATABASE_URL: the import's tests need a Postgres with "
                "pgvector (test_vector_store.py's docstring)", allow_module_level=True)

SECRET = "Payroll export: Bob 98765"
WIDTH = 8


# -- the stand-in embedding server ---------------------------------------------


class Fake:
    def __init__(self):
        self.version = "0.40.19"
        self.lowercase = False
        self.inputs = []          # every text sent to /api/embed, in order
        self.embed_calls = 0
        self.fail = []            # statuses to answer first, one per call
        self.die_after = None     # embed calls answered before every later one is a 500
        self.redirect_to = None
        self.paths = []
        self.headers = []

    def vector(self, text):
        t = text.lower() if self.lowercase else text
        h = hashlib.sha256(t.encode("utf-8")).digest()
        return [(b - 127.5) / 127.5 for b in h[:WIDTH]]


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body=None, headers=()):
        raw = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        fake = self.server.fake
        fake.paths.append(("GET", self.path))
        if self.path == "/api/version":
            return self._send(200, {"version": fake.version})
        return self._send(404, {"error": "no"})

    def do_POST(self):
        fake = self.server.fake
        fake.paths.append(("POST", self.path))
        fake.headers.append({k.lower(): v for k, v in self.headers.items()})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/api/embed":
            return self._send(404, {"error": "no"})
        if fake.redirect_to:
            return self._send(302, None, [("Location", fake.redirect_to)])
        fake.embed_calls += 1
        if fake.fail:
            return self._send(fake.fail.pop(0), {"error": "busy"})
        if fake.die_after is not None and fake.embed_calls > fake.die_after:
            return self._send(500, {"error": "gone"})
        fake.inputs.extend(body["input"])
        return self._send(200, {"model": body["model"],
                                "embeddings": [fake.vector(t) for t in body["input"]]})


@pytest.fixture
def server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.fake = Fake()
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    srv.base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def store():
    c = vs.PgVectorClient(DSN, password=PASSWORD or None, pool_size=2)
    c.list_collections()

    def wipe():
        with c._cursor() as cur:
            cur.execute("TRUNCATE az_vector_records, az_vector_collections")

    wipe()
    yield c
    wipe()
    c.close()


# -- the export file -------------------------------------------------------------


def _records(prefix, n):
    out = []
    for i in range(n):
        meta = {"source": f"{prefix}-doc-{i % 4}.md", "chunk": i}
        if i % 3 == 0:
            meta.update(trust="curated", from_file="true")
        elif i % 3 == 1:
            meta["auto_generated"] = "true"
        if i % 5 == 0:
            meta["pii_flagged"] = True
        if i % 7 == 0:
            meta["score"] = 0.125
        out.append((f"{prefix}-{i:03d}", f"{SECRET} {prefix} Chunk {i}: Mixed Case text.", meta))
    return out


def _collections():
    return [("knowledge_base", {"hnsw:space": "cosine"}, _records("kb", 25)),
            ("kb_sales", None, _records("sales", 6) + [("sales-none", "No metadata here", None)]),
            ("kb_empty", {"hnsw:space": "cosine"}, [])]


def _write(path, collections=None, end=True, extra_lines=()):
    collections = _collections() if collections is None else collections
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(_line({"type": "header", "format": "az-vector-export", "version": 1,
                       "exported_at": "2026-12-01T00:00:00Z", "source": "chromadb",
                       "chromadb_version": "0.5.23"}))
        for name, meta, recs in collections:
            f.write(_line({"type": "collection", "name": name, "metadata": meta,
                           "count": len(recs)}))
            for rid, doc, m in recs:
                f.write(_line({"type": "record", "collection": name, "id": rid,
                               "document": doc, "metadata": m}))
        for line in extra_lines:
            f.write(line)
        if end:
            counts = {name: len(recs) for name, _, recs in collections}
            f.write(_line({"type": "end", "collections": counts,
                           "records": sum(counts.values())}))
    return str(path)


def _run(server, path, *more, sleeps=None, env=None):
    out, err = io.StringIO(), io.StringIO()
    argv = ["--in", str(path), "--embed-base", server.base, "--embed-model",
            "nomic-embed-text", "--database-url", DSN, "--batch-size", "4", "--retries", "0",
            *more]
    code = vi.main(argv, env={"VECTOR_DB_PASSWORD": PASSWORD, **(env or {})}, out=out, err=err,
                   sleep=(sleeps.append if sleeps is not None else (lambda s: None)))
    return code, out.getvalue(), err.getvalue()


def _rows(store, name):
    got = store.get_collection(name).get(include=["documents", "metadatas", "embeddings"])
    return {i: (d, m, e) for i, d, m, e in zip(got["ids"], got["documents"],
                                                got["metadatas"], got["embeddings"])}


# -- a whole run -----------------------------------------------------------------


def test_a_run_writes_every_record_verbatim_stamps_each_collection_and_verifies(
        tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    code, out, err = _run(server, path)
    assert code == 0, err
    assert "verify: the store holds the export (32 records)" in out
    for name, _, recs in _collections():
        col = store.get_collection(name)
        rows = _rows(store, name)
        assert set(rows) == {rid for rid, _, _ in recs}
        for rid, doc, meta in recs:
            assert rows[rid][0] == doc and rows[rid][1] == meta
            assert np.allclose(rows[rid][2], server.fake.vector(doc), atol=1e-6)
        stamp = col.read_embedder()
        assert stamp["model"] == "nomic-embed-text"
        assert stamp["server_version"] == "0.40.19" and stamp["prefix_mode"] == "none"
        assert stamp["dimension"] == WIDTH
        assert stamp["probe_sha256"] == es.probe_sha256(server.fake.vector(es.PROBE_TEXT))
    # The index's own settings stay behind; the rows keep their order.
    assert store.get_collection("knowledge_base").metadata is None
    assert store.get_collection("kb_sales").get(include=[])["ids"][-1] == "sales-none"
    # Nothing printed names a document or a source.
    assert SECRET not in out + err and "doc-1.md" not in out + err
    assert "plan: knowledge_base (new): keep 0, embed 25" in out


def test_task_prefixes_feed_each_document_as_a_document_and_stamp_the_mode(
        tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    code, _, err = _run(server, path, "--prefix-mode", "nomic")
    assert code == 0, err
    docs = [t for t in server.fake.inputs if t != es.PROBE_TEXT]
    assert docs and all(t.startswith("search_document: ") for t in docs)
    assert es.PROBE_TEXT in server.fake.inputs          # the probe goes in bare
    row = _rows(store, "kb_sales")["sales-001"]
    assert row[0].startswith(SECRET)                     # stored text has no prefix
    assert np.allclose(row[2], server.fake.vector("search_document: " + row[0]), atol=1e-6)
    assert store.get_collection("kb_sales").read_embedder()["prefix_mode"] == "nomic"


def test_a_run_that_stops_part_way_resumes_where_it_stopped(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    server.fake.die_after = 4        # the probe and three batches of four
    code, out, err = _run(server, path)
    assert code == 1
    assert "run the same command again to resume" in err and SECRET not in err
    written = store.get_collection("knowledge_base").count()
    assert written == 12
    server.fake.die_after = None
    server.fake.inputs.clear()
    code, out, err = _run(server, path, "--sample", "0")
    assert code == 0, err
    assert "plan: knowledge_base (exists, nomic-embed-text@0.40.19/none): keep 12, embed 13" in out
    # Only what was missing was embedded again, besides the probe.
    assert len([t for t in server.fake.inputs if t != es.PROBE_TEXT]) == 32 - 12
    assert store.get_collection("knowledge_base").count() == 25


def test_a_row_with_other_content_is_replaced_whole(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    assert _run(server, path)[0] == 0
    col = store.get_collection("kb_sales")
    col.update(ids=["sales-002"], metadatas=[{"stray": "key", "source": "elsewhere"}])
    code, out, err = _run(server, path)
    assert code == 0, err
    assert "kb_sales (exists, nomic-embed-text@0.40.19/none): keep 6, embed 1 (1 replacing" in out
    assert _rows(store, "kb_sales")["sales-002"][1] == dict(_records("sales", 6)[2][2])


# -- verification ----------------------------------------------------------------


def test_verify_names_a_source_count_that_differs_and_exits_one(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    assert _run(server, path)[0] == 0
    store.get_collection("knowledge_base").update(
        ids=["kb-001"], metadatas=[{"source": "kb-doc-2.md"}])
    code, out, err = _run(server, path, "--verify-only")
    assert code == 1
    assert "knowledge_base: source kb-doc-1.md: 5 stored, the export 6" in err
    assert "knowledge_base: source kb-doc-2.md: 7 stored, the export 6" in err
    assert SECRET not in out + err


def test_verify_names_a_trust_tier_that_differs(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    assert _run(server, path)[0] == 0
    store.get_collection("kb_sales").update(ids=["sales-001"], metadatas=[{"trust": "external"}])
    code, _, err = _run(server, path, "--verify-only")
    assert code == 1
    assert "kb_sales: tier external: 1 stored, the export 0" in err
    assert "kb_sales: trust external: 1 stored, the export 0" in err


def test_verify_finds_a_vector_that_is_not_its_texts(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    assert _run(server, path)[0] == 0
    col = store.get_collection("knowledge_base")
    swapped = server.fake.vector("something else entirely")
    col.update(ids=["kb-000"], embeddings=[swapped])
    code, _, err = _run(server, path, "--verify-only", "--sample", "25")
    assert code == 1
    assert "knowledge_base: 1 of 25 sampled ids: stored vector is not its text's embedding" in err


def test_verify_finds_a_missing_row(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    assert _run(server, path)[0] == 0
    store.get_collection("kb_sales").delete(ids=["sales-none"])
    code, _, err = _run(server, path, "--verify-only")
    assert code == 1
    assert "kb_sales: 6 records, the export 7" in err
    assert "kb_sales: 1 of 7 sampled ids: not in the store" in err


# -- refusals before anything is written ------------------------------------------


def test_a_store_stamped_by_another_embedder_is_refused_and_left_alone(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    server.fake.version = "0.22.1"
    assert _run(server, path)[0] == 0
    before = _rows(store, "kb_sales")
    server.fake.version = "0.40.19"
    code, out, err = _run(server, path)
    assert code == 2
    assert ("REFUSED: kb_sales is stamped by nomic-embed-text@0.22.1/none, not this embedder "
            "(server_version 0.22.1 != 0.40.19)") in out
    assert "nothing was written" in err
    assert _rows(store, "kb_sales").keys() == before.keys()


def test_a_lowercasing_engine_is_refused_by_its_probe(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    assert _run(server, path)[0] == 0
    server.fake.lowercase = True             # same name, same version, new vectors
    code, out, _ = _run(server, path)
    assert code == 2
    assert "REFUSED: knowledge_base is stamped by nomic-embed-text@0.40.19/none" in out
    assert "probe cosine" in out


def test_a_store_holding_ids_the_export_does_not_is_refused(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    col = store.get_or_create_collection("kb_sales")
    col.add(ids=["someone-else"], embeddings=[[1.0] * WIDTH], documents=["x"],
            metadatas=[{"source": "x"}])
    code, out, _ = _run(server, path)
    assert code == 2
    assert "REFUSED: kb_sales holds 1 ids the export does not" in out
    assert store.get_collection("kb_sales").count() == 1
    assert store.list_collections()[0].name == "kb_sales"      # nothing else was made


def test_rows_with_no_stamp_are_refused(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    col = store.get_or_create_collection("kb_sales")
    recs = _records("sales", 6)
    col.add(ids=[recs[0][0]], embeddings=[[1.0] * WIDTH], documents=[recs[0][1]],
            metadatas=[recs[0][2]])
    code, out, _ = _run(server, path)
    assert code == 2
    assert "REFUSED: kb_sales holds rows and no embedder stamp" in out


@pytest.mark.parametrize("shape, says", [
    ("no-end", "cut short"),
    ("no-text", "no text to embed"),
    ("nested-meta", "would refuse"),
    ("dup-id", "repeated"),
    ("bad-name", "collection name"),
    ("not-json", "line 3 is not JSON"),
    ("count", "its line counts"),
])
def test_an_export_that_is_not_whole_is_refused_before_anything(tmp_path, server, store,
                                                                shape, says):
    recs = _records("kb", 3)
    cols = [("knowledge_base", None, recs)]
    kwargs = {}
    if shape == "no-end":
        kwargs["end"] = False
    elif shape == "no-text":
        cols = [("knowledge_base", None, recs + [("kb-x", None, None)])]
    elif shape == "nested-meta":
        cols = [("knowledge_base", None, recs + [("kb-x", "t", {"a": {"b": 1}})])]
    elif shape == "dup-id":
        cols = [("knowledge_base", None, recs + [recs[0]])]
    elif shape == "bad-name":
        cols = [("kb", None, recs)]
    path = _write(tmp_path / "v.jsonl", cols, **kwargs)
    if shape == "not-json":
        lines = open(path, encoding="utf-8").read().splitlines(True)
        lines[2] = "{not json\n"
        open(path, "w", encoding="utf-8").write("".join(lines))
    if shape == "count":
        lines = open(path, encoding="utf-8").read().splitlines(True)
        lines.insert(2, _line({"type": "record", "collection": "knowledge_base", "id": "kb-y",
                               "document": "y", "metadata": None}))
        open(path, "w", encoding="utf-8").write("".join(lines))
    code, out, err = _run(server, path)
    assert code == 2
    assert says in err
    assert server.fake.embed_calls == 0
    assert store.list_collections() == []
    assert SECRET not in out + err


# -- the dry run -----------------------------------------------------------------


def test_a_dry_run_embeds_nothing_and_writes_nothing(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    code, out, err = _run(server, path, "--dry-run")
    assert code == 0, err
    assert server.fake.embed_calls == 0
    assert ("GET", "/api/version") in server.fake.paths
    assert store.list_collections() == []
    assert "embedder: nomic-embed-text@0.40.19/none" in out
    assert "plan: knowledge_base (new): keep 0, embed 25 (0 replacing other content) in 7 batches" in out
    assert "dry run: nothing was embedded or written" in out


def test_a_dry_run_says_it_would_refuse_another_model(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl")
    assert _run(server, path)[0] == 0
    calls = server.fake.embed_calls
    out, err = io.StringIO(), io.StringIO()
    code = vi.main(["--in", path, "--embed-base", server.base, "--embed-model",
                    "mxbai-embed-large", "--database-url", DSN, "--dry-run"],
                   env={"VECTOR_DB_PASSWORD": PASSWORD}, out=out, err=err)
    assert code == 2
    assert "REFUSED: kb_sales is stamped by nomic-embed-text@0.40.19/none" in out.getvalue()
    # And another server version, read from /api/version with nothing embedded.
    server.fake.version = "0.41.0"
    code, said, _ = _run(server, path, "--dry-run")
    assert code == 2 and "(server_version 0.40.19 != 0.41.0)" in said
    assert server.fake.embed_calls == calls          # neither dry run embedded anything


def test_a_dry_run_on_a_database_with_no_tables_makes_none(tmp_path, server, store):
    with store._cursor() as cur:
        cur.execute("DROP TABLE az_vector_records, az_vector_collections")
    try:
        path = _write(tmp_path / "v.jsonl")
        code, out, err = _run(server, path, "--dry-run")
        assert code == 0, err
        assert "plan: kb_sales (new)" in out
        with store._cursor() as cur:
            cur.execute("SELECT to_regclass('az_vector_collections') IS NULL")
            assert cur.fetchone()[0] is True
    finally:
        vs.PgVectorClient(DSN, password=PASSWORD or None, pool_size=1).list_collections()


# -- the embedding server: retries, redirects, the URL -----------------------------


def test_a_busy_server_is_retried_with_a_growing_pause(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl", [("kb_sales", None, _records("sales", 3))])
    server.fake.fail = [503, 429, 502]
    sleeps = []
    code, _, err = _run(server, path, "--retries", "3", sleeps=sleeps)
    assert code == 0, err
    assert sleeps == [2.0, 4.0, 8.0]


def test_a_server_that_keeps_failing_stops_the_run_with_a_resume_line(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl", [("kb_sales", None, _records("sales", 3))])
    server.fake.fail = [503] * 10
    code, _, err = _run(server, path, "--retries", "2")
    assert code == 1
    assert "failed 3 times" in err


def test_a_redirect_is_not_followed(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl", [("kb_sales", None, _records("sales", 3))])
    other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    other.fake = Fake()
    threading.Thread(target=other.serve_forever, daemon=True).start()
    try:
        server.fake.redirect_to = f"http://127.0.0.1:{other.server_address[1]}/api/embed"
        code, _, err = _run(server, path)
        assert code == 1
        assert "HTTP 302" in err
        assert other.fake.paths == []
        assert store.list_collections() == []
    finally:
        other.shutdown()
        other.server_close()


@pytest.mark.parametrize("url, says", [
    ("http://user:pw@127.0.0.1:1", "no user name or password"),
    ("http://token@127.0.0.1:1", "no user name or password"),
    ("ftp://127.0.0.1:1", "http or https"),
    ("file:///etc/passwd", "http or https"),
    ("http://127.0.0.1:1/?x=1", "no query"),
    ("http://127.0.0.1:1/#f", "no query"),
    ("http:///api", "names a host"),
    ("http://127.0.0.1:port", "port"),
    ("http://127.0.0.1:1/ x", "no spaces"),
])
def test_an_embed_base_url_of_another_shape_is_refused(tmp_path, url, says, store):
    path = _write(tmp_path / "v.jsonl")
    out, err = io.StringIO(), io.StringIO()
    code = vi.main(["--in", path, "--embed-base", url, "--embed-model", "m",
                    "--database-url", DSN], env={"VECTOR_DB_PASSWORD": PASSWORD},
                   out=out, err=err)
    assert code == 2
    assert says in err.getvalue()
    assert "pw" not in err.getvalue().replace("password", "")


def test_a_header_is_read_from_the_environment_and_never_shown(tmp_path, server, store):
    path = _write(tmp_path / "v.jsonl", [("kb_sales", None, _records("sales", 2))])
    code, out, err = _run(server, path, "--header-env", "CF-Access-Client-Secret:TUNNEL_SECRET",
                          env={"TUNNEL_SECRET": "s3cr3t-value"})
    assert code == 0, err
    assert server.fake.headers
    assert all(h.get("cf-access-client-secret") == "s3cr3t-value" for h in server.fake.headers)
    assert "s3cr3t-value" not in out + err


def test_a_header_goes_only_over_https_or_to_loopback():
    with pytest.raises(vi.Refused, match="https"):
        vi.Embedder("http://10.0.0.5:11434", "m", headers={"X-Key": "v"})
    vi.Embedder("https://embed.example", "m", headers={"X-Key": "v"})
    vi.Embedder("http://127.0.0.1:11434", "m", headers={"X-Key": "v"})
    with pytest.raises(vi.Refused, match="no TUNNEL"):
        vi.headers_from_env(["X-Key:TUNNEL"], {})
    with pytest.raises(vi.Refused):
        vi.headers_from_env(["no-colon"], {})


def test_the_trust_tier_follows_the_backends_rule():
    """backend/tests/test_vector_import_tier_mirror.py holds this to the
    backend's own derive_trust."""
    assert vi.trust_tier({"trust": "external", "from_file": "true"}) == "external"
    assert vi.trust_tier({"auto_generated": "true"}) == "system"
    assert vi.trust_tier({"from_file": "true"}) == "curated"
    assert vi.trust_tier({"trust": "bogus"}) == "untrusted"
    assert vi.trust_tier(None) == "untrusted"


# -- the next embedder: a Postgres store, exported and embedded again ---------------


def test_a_postgres_store_exports_the_same_file_and_imports_under_a_new_embedder(
        tmp_path, server, store, monkeypatch):
    """The path for the next change of embedder, when there is no chromadb
    left (docs/runbook.md, "Moving a store to another embedder"): the store
    exported by vector_export --from-database is the export it was made
    from, record for record, and imports under another embedder version into
    an empty store."""
    from az_core import vector_export as ve

    first = _write(tmp_path / "first.jsonl")
    assert _run(server, first)[0] == 0
    monkeypatch.setenv("VECTOR_DB_PASSWORD", PASSWORD)
    again = tmp_path / "again.jsonl"
    assert ve.run(["--from-database", DSN, "--out", str(again)]) == 0
    a = [json.loads(l) for l in open(first, encoding="utf-8")]
    b = [json.loads(l) for l in open(again, encoding="utf-8")]
    assert b[0]["source"] == "postgres"

    def body(lines):
        return [(l["type"], l.get("name"), l.get("collection"), l.get("id"), l.get("document"),
                 l.get("metadata") if l["type"] == "record" else l.get("count"))
                for l in lines[1:-1]]

    assert sorted(body(a)) == sorted(body(b))
    assert a[-1] == b[-1]
    with store._cursor() as cur:
        cur.execute("TRUNCATE az_vector_records, az_vector_collections")
    server.fake.version = "0.41.0"
    code, out, err = _run(server, str(again))
    assert code == 0, err
    assert store.get_collection("kb_sales").read_embedder()["server_version"] == "0.41.0"


def test_an_export_from_a_database_makes_no_tables(tmp_path, store, monkeypatch):
    from az_core import vector_export as ve

    with store._cursor() as cur:
        cur.execute("DROP TABLE az_vector_records, az_vector_collections")
    try:
        monkeypatch.setenv("VECTOR_DB_PASSWORD", PASSWORD)
        out = tmp_path / "v.jsonl"
        assert ve.run(["--from-database", DSN, "--out", str(out)]) == 1
        assert not out.exists()
        with store._cursor() as cur:
            cur.execute("SELECT to_regclass('az_vector_collections') IS NULL")
            assert cur.fetchone()[0] is True
    finally:
        vs.PgVectorClient(DSN, password=PASSWORD or None, pool_size=1).list_collections()
