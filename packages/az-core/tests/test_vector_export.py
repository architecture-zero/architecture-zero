"""The export half of moving a store (az_core.vector_export, 2026-12-01).

It runs in the OLD image, beside chromadb 0.5.23; CI has no chromadb, so
these drive it with a stand-in shaped like chromadb's client (the calls the
export makes: list_collections, count, get by include and by ids). The real
chromadb path was run by hand against a 0.5.23 store in the old image
(docs/runbook.md, "Moving the store to Postgres").

FIX: every test fails on the code before it (no such module), except the
lone-file test, which pins what the module must stay."""

import ast
import io
import json
import os
import pathlib
import stat
import sys

import pytest

from az_core import vector_export as ve

SECRET_TEXT = "Quarterly salary table: Alice 123456"


class FakeCollection:
    def __init__(self, name, records, metadata=None, count=None, answer=None):
        self.name = name
        self.metadata = metadata
        self._records = records              # [(id, document, metadata)]
        self._count = count
        self._answer = answer                # tampering hook for a page
        self.calls = []

    def count(self):
        return len(self._records) if self._count is None else self._count

    def get(self, ids=None, include=None, limit=None, offset=None):
        self.calls.append({"ids": ids, "include": include})
        rows = self._records if ids is None else [r for r in self._records if r[0] in set(ids)]
        if ids is not None:
            rows = list(reversed(rows))          # chromadb promises no order
        out = {"ids": [r[0] for r in rows]}
        if include and "documents" in include:
            out["documents"] = [r[1] for r in rows]
        else:
            out["documents"] = None
        if include and "metadatas" in include:
            out["metadatas"] = [r[2] for r in rows]
        else:
            out["metadatas"] = None
        if self._answer and ids is not None:
            out = self._answer(out)
        return out


class FakeClient:
    def __init__(self, cols):
        self._cols = cols

    def list_collections(self):
        return list(self._cols)


def _records(prefix, n):
    return [(f"{prefix}-{i}", f"{SECRET_TEXT} row {i}\nline two 'q' \"dq\" caf\u00e9",
             {"source": f"doc-{i % 3}.md", "chunk": i, "flag": i % 2 == 0, "score": 0.5})
            for i in range(n)]


def _store():
    return FakeClient([
        FakeCollection("knowledge_base", _records("kb", 7),
                       metadata={"hnsw:space": "cosine"}),
        FakeCollection("kb_sales", _records("s", 3) + [("s-none", "no metadata", None)]),
        FakeCollection("kb_empty", []),
    ])


def _lines(text):
    return [json.loads(line) for line in text.splitlines()]


def test_the_file_is_a_header_each_collection_then_its_records_and_an_end():
    buf = io.StringIO()
    counts = ve.export_store(_store(), buf, page_size=2, chromadb_version="0.5.23")
    assert counts == {"kb_empty": 0, "kb_sales": 4, "knowledge_base": 7}
    lines = _lines(buf.getvalue())
    assert lines[0]["type"] == "header" and lines[0]["format"] == "az-vector-export"
    assert lines[0]["version"] == 1 and lines[0]["chromadb_version"] == "0.5.23"
    assert lines[-1] == {"type": "end", "collections": counts, "records": 11}
    kinds = [(l["type"], l.get("name") or l.get("collection")) for l in lines[1:-1]]
    assert kinds[0] == ("collection", "kb_empty")
    assert kinds[1] == ("collection", "kb_sales")
    assert kinds[6] == ("collection", "knowledge_base")
    # Verbatim, in the store's own id order, whatever order a page answered.
    sales = [l for l in lines if l.get("collection") == "kb_sales"]
    assert [l["id"] for l in sales] == ["s-0", "s-1", "s-2", "s-none"]
    assert sales[0]["document"].startswith(SECRET_TEXT)
    assert sales[0]["metadata"] == {"source": "doc-0.md", "chunk": 0, "flag": True, "score": 0.5}
    assert sales[3]["metadata"] is None
    kb_line = next(l for l in lines if l.get("name") == "knowledge_base")
    assert kb_line["metadata"] == {"hnsw:space": "cosine"} and kb_line["count"] == 7


def test_ids_come_first_then_records_by_id_never_by_offset():
    store = _store()
    ve.export_store(store, io.StringIO(), page_size=3)
    kb = store.list_collections()[0]
    assert kb.calls[0] == {"ids": None, "include": []}
    assert all(c["ids"] is not None for c in kb.calls[1:])
    assert [len(c["ids"]) for c in kb.calls[1:]] == [3, 3, 1]


def test_only_the_collections_named():
    buf = io.StringIO()
    assert ve.export_store(_store(), buf, collections=["kb_sales"]) == {"kb_sales": 4}
    with pytest.raises(ve.ExportError, match="no collection named kb_gone"):
        ve.export_store(_store(), io.StringIO(), collections=["kb_gone"])


@pytest.mark.parametrize("col, says", [
    (FakeCollection("kb_x", _records("x", 3), count=4), "counts 4"),
    (FakeCollection("kb_x", _records("x", 2) + [("x-0", "again", None)]), "twice"),
    (FakeCollection("kb_x", _records("x", 3),
                    answer=lambda o: {**o, "ids": o["ids"][:-1], "documents": o["documents"][:-1],
                                      "metadatas": o["metadatas"][:-1]}), "did not answer"),
    (FakeCollection("kb_x", _records("x", 3),
                    answer=lambda o: {**o, "documents": o["documents"][:-1]}), "differ in length"),
    (FakeCollection("kb_x", [("x-0", 5, None)]), "not text"),
    (FakeCollection("kb_x", [("x-0", "t", ["not", "a", "mapping"])]), "not a mapping"),
])
def test_a_store_that_does_not_add_up_stops_the_export(col, says):
    with pytest.raises(ve.ExportError, match=says):
        ve.export_store(FakeClient([col]), io.StringIO())


# -- the command: where the file may go, and what it says ----------------------


@pytest.fixture
def outdir(tmp_path):
    d = tmp_path / "export"
    d.mkdir(mode=0o700)
    return d


def test_the_file_is_owner_only_and_the_output_names_no_document(outdir, capsys):
    out = outdir / "v.jsonl"
    assert ve.run(["--persist-dir", str(outdir.parent / "data"), "--out", str(out)],
                  client=_store(), chromadb_version="0.5.23") == 0
    said = capsys.readouterr()
    assert SECRET_TEXT not in said.out + said.err and "doc-0.md" not in said.out + said.err
    assert "kb_sales: 4" in said.out and "total: 11 records in 3 collections" in said.out
    assert _lines(out.read_text(encoding="utf-8"))[-1]["records"] == 11
    if os.name == "posix":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_an_existing_file_is_never_written_over(outdir, capsys):
    out = outdir / "v.jsonl"
    out.write_text("keep me", encoding="utf-8")
    assert ve.run(["--out", str(out)], client=_store()) == 2
    assert out.read_text(encoding="utf-8") == "keep me"
    assert "exists" in capsys.readouterr().err


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name != "posix", reason="posix links")
def test_a_link_at_the_path_is_refused_and_its_target_untouched(outdir):
    target = outdir / "target.txt"
    target.write_text("t", encoding="utf-8")
    link = outdir / "v.jsonl"
    os.symlink(target, link)
    assert ve.run(["--out", str(link)], client=_store()) == 2
    assert target.read_text(encoding="utf-8") == "t"


def test_inside_a_git_working_tree_is_refused(tmp_path, capsys):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    out = repo / "sub" / "v.jsonl"
    assert ve.run(["--out", str(out)], client=_store()) == 2
    assert not out.exists()
    assert "git working tree" in capsys.readouterr().err


def test_inside_the_stores_own_folder_is_refused(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    assert ve.run(["--persist-dir", str(data), "--out", str(data / "v.jsonl")],
                  client=_store()) == 2
    assert not (data / "v.jsonl").exists()


def test_a_missing_folder_is_refused(tmp_path):
    assert ve.run(["--out", str(tmp_path / "nowhere" / "v.jsonl")], client=_store()) == 2


def test_a_failure_part_way_leaves_no_file_and_names_no_document(outdir, capsys):
    def boom(o):
        raise RuntimeError(SECRET_TEXT)
    store = FakeClient([FakeCollection("kb_a", _records("a", 2)),
                        FakeCollection("kb_b", _records("b", 2), answer=boom)])
    out = outdir / "v.jsonl"
    assert ve.run(["--out", str(out)], client=store) == 1
    assert not out.exists()
    said = capsys.readouterr()
    assert SECRET_TEXT not in said.out + said.err
    assert "RuntimeError" in said.err


def test_without_chromadb_it_says_where_to_run(outdir, capsys, monkeypatch):
    monkeypatch.setitem(sys.modules, "chromadb", None)
    data = outdir.parent / "data"
    data.mkdir()
    (data / "chroma.sqlite3").write_bytes(b"")
    assert ve.run(["--persist-dir", str(data), "--out", str(outdir / "v.jsonl")]) == 2
    assert "chromadb is not installed" in capsys.readouterr().err
    assert not (outdir / "v.jsonl").exists()


def test_it_runs_as_a_lone_file_in_an_old_image():
    """It is mounted into the image that ran chromadb, which has an older
    az_core or none: nothing outside the standard library at the top."""
    src = pathlib.Path(ve.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    top = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            top.add((node.module or "").split(".")[0])
    assert top <= set(sys.stdlib_module_names), top - set(sys.stdlib_module_names)
    anywhere = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            anywhere |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            anywhere.add((node.module or "").split(".")[0])
    # chromadb for the old store, az_core's vector store for a Postgres one:
    # each inside the function that opens its store, never at the top.
    assert anywhere - set(sys.stdlib_module_names) == {"chromadb", "az_core"}
