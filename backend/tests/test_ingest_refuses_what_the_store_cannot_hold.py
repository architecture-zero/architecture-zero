"""/api/ingest refuses a record the vector store cannot hold, before it
touches the store (2026-12-01).

The store (az_core.vector_store) refuses an id over 512 characters or holding
a NUL, and a metadata value that is not a string, a finite number or a bool.
The route asked nothing first, so such a request reached the write - after
the write had dropped the row stored under that id to replace it
(database._drop_held_rows) - and answered 500 with the row gone. Found by the
change's security read.

FIX: a 422 with fixed words that echo nothing, before any read, scan, embed
or write; and the store's checks run before the drop in every
drop-then-write (database._write_chunk, add_documents_batch, _replace_rows),
so a refused write leaves the stored row where it is.
CONTROL: a record the store takes is written as before, NUL characters in its
text taken out.
"""
import math

import pytest

import app.database as database

DETAIL_START = "The doc_id, text or metadata cannot be stored"


def _ingest(client, headers, doc_id="refusal-probe", text="A page of the handbook.", **metadata):
    metadata.setdefault("source", "refusal-probe.md")
    return client.post("/api/ingest", headers=headers, json={
        "doc_id": doc_id, "text": text, "department": "general", "metadata": metadata})


@pytest.fixture
def writes(monkeypatch):
    """Every step of the route's write, recorded instead of run."""
    from app.routers import kb
    calls = []
    monkeypatch.setattr(kb, "chunk_metadata", lambda ids, dept=None: calls.append("read") or {})
    monkeypatch.setattr(kb, "_prepare_chunk",
                        lambda *a, **kw: calls.append("embed") or (None, a[2], [0.0]))
    monkeypatch.setattr(kb, "_write_chunk", lambda *a, **kw: calls.append(("write", a[1], a[2])))
    return calls


@pytest.mark.parametrize("doc_id, metadata", [
    ("x" * 513, {}),
    ("a\x00b", {}),
    ("probe", {"tags": ["a", "b"]}),
    ("probe", {"nested": {"a": 1}}),
    ("probe", {"empty": None}),
    ("probe", {"bad": "a\x00b"}),
])
def test_a_record_the_store_cannot_hold_is_a_422_before_anything_runs(
        client, admin_headers, writes, doc_id, metadata):
    r = _ingest(client, admin_headers, doc_id=doc_id, **metadata)
    assert r.status_code == 422, r.text
    assert r.json()["detail"].startswith(DETAIL_START)
    assert writes == [], writes
    for sent in (doc_id[:40], "a\x00b"):
        assert sent not in r.text or sent in DETAIL_START


def test_a_non_finite_number_is_refused_too(client, admin_headers, writes):
    """JSON as Python reads it carries NaN; Postgres's json does not."""
    r = client.post("/api/ingest", headers={**admin_headers, "Content-Type": "application/json"},
                    content=('{"doc_id": "probe", "text": "A page.", "department": "general",'
                             ' "metadata": {"source": "p.md", "score": NaN}}'))
    assert r.status_code == 422, r.text
    assert writes == []


def test_control_a_record_the_store_takes_is_written_without_its_nul(client, admin_headers, writes):
    r = _ingest(client, admin_headers, doc_id="probe-ok", text="A page\x00 of text.",
                chunk=3, score=0.5, flagged=False)
    assert r.status_code == 200, r.text
    (write,) = [c for c in writes if isinstance(c, tuple)]
    assert write[1] == "probe-ok" and write[2] == "A page of text."


def test_a_refused_write_leaves_the_stored_row_where_it_is(monkeypatch, vector_store):
    """On the real store: the write a refusal stops never dropped the row it
    would have replaced. Before the change the drop ran first and the
    store's refusal came after it."""
    col = vector_store.create_collection(database.GLOBAL_COLLECTION)
    col.add(ids=["held"], embeddings=[[1.0, 0.0, 0.0]], documents=["The stored text."],
            metadatas=[{"source": "held.md"}])
    for bad_meta, bad_text in (({"source": "held.md", "tags": ["a"]}, "New text."),
                               ({"source": "held.md", "score": math.nan}, "New text."),
                               ({"source": "held.md"}, "New\x00text.")):
        with pytest.raises(ValueError):
            database._write_chunk(col, "held", bad_text, bad_meta, [0.0, 1.0, 0.0])
        with pytest.raises(ValueError):
            database._replace_rows(col, [("held", bad_text, bad_meta, [0.0, 1.0, 0.0])])
    monkeypatch.setattr(database, "_get_collection", lambda department=None: col)
    monkeypatch.setattr(database, "_embed_batch", lambda texts: [[0.0, 1.0, 0.0]] * len(texts))
    with pytest.raises(ValueError):
        database.add_documents_batch([("held", "New text.", {"source": "held.md", "x": [1]})])
    got = col.get(ids=["held"])
    assert got["documents"] == ["The stored text."]
    assert got["metadatas"] == [{"source": "held.md"}]
