"""The backup carries the vector store as one dump (2026-12-01).

The store is Postgres, a database of its own, so nothing of it sits in the
data directory the backup copies. run_backup writes it into the archive as
vector-store.sql: the store's dump (az_core.vector_store.dump, one REPEATABLE
READ snapshot), a psql script that recreates and refills it. Until that day
the store was an embedded chromadb in the data directory, and the backup
flushed its HNSW tail before copying its files (this file was
test_backup_flush.py and pinned that flush).

FIX: the archive holds the dump; a dump left in the data directory by a
restore is replaced by this one; a dump that fails leaves an archive of the
rest but is no backup - a 503 that names it, an ERROR line, nothing recorded
as the last backup, no older archive pruned - and the scheduled job records
the failure. End to end on a real store: the scheduled job's archive puts the
store back whole.
CONTROL: everything else in the data directory is archived as before.
"""
import logging
import tarfile

import pytest
from fastapi import HTTPException

from app import database
from app.routers import admin

_OWNER = {"id": 1, "username": "owner", "role": "owner"}
DUMP = admin.VECTOR_DUMP_FILE


class _Lines(logging.Handler):
    """The app logger's lines, as (level, event, fields)."""

    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage(),
                           dict(getattr(record, "data", {}))))


@pytest.fixture
def lines():
    from app.logger import get_logger
    handler = _Lines()
    get_logger().addHandler(handler)
    yield handler.lines
    get_logger().removeHandler(handler)


@pytest.fixture
def data_dir(monkeypatch, tmp_path):
    """A data directory with a file, a folder, and a dump a restore left."""
    data = tmp_path / "data"
    (data / "folder").mkdir(parents=True)
    (data / "folder" / "inside.txt").write_text("kept", encoding="utf-8")
    (data / "notes.txt").write_text("kept", encoding="utf-8")
    (data / DUMP).write_text("-- an old dump a restore left behind\n", encoding="utf-8")
    monkeypatch.setattr(admin, "_DATA_DIR", str(data))
    monkeypatch.setattr(admin, "_BACKUP_DIR", str(data / "backups"))
    return data


class _Store:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    def dump(self, out):
        self.calls += 1
        if self.fail:
            out.write(b"-- half a dump")
            raise RuntimeError("could not connect to the vector database")
        out.write(b"-- Architecture Zero vector store dump, format 1\nCOMMIT;\n")
        return {"collections": 2, "records": 7}


def _archive(data, name=None):
    archives = sorted((data / "backups").glob("*.tar.gz"))
    archive = archives[-1] if name is None else data / "backups" / name
    with tarfile.open(archive) as t:
        return {m.name.lstrip("./"): (t.extractfile(m).read() if m.isfile() else None)
                for m in t.getmembers()}


def test_the_archive_carries_the_store_as_one_dump(monkeypatch, data_dir, lines):
    store = _Store()
    monkeypatch.setattr(database, "client", store)
    out = admin.run_backup(current_user=_OWNER)
    assert out["status"] == "completed" and store.calls == 1
    files = _archive(data_dir)
    assert files[DUMP].startswith(b"-- Architecture Zero vector store dump")
    assert files["notes.txt"] == b"kept" and files["folder/inside.txt"] == b"kept"
    assert ("INFO", "backup_vector_dump", {"collections": 2, "records": 7}) in lines


def test_a_dump_a_restore_left_is_replaced_by_this_ones(monkeypatch, data_dir):
    monkeypatch.setattr(database, "client", _Store())
    admin.run_backup(current_user=_OWNER)
    assert b"left behind" not in _archive(data_dir)[DUMP]


def test_a_dump_that_fails_is_no_backup_but_the_rest_is_kept(monkeypatch, data_dir, lines):
    from app.config import get_config, set_config
    set_config("last_backup_file", "az_backup_earlier.tar.gz")
    # An archive older than the retention window: a whole backup must not
    # age it out behind a partial one.
    old = data_dir / "backups"
    old.mkdir()
    ancient = old / "az_backup_19990101_000000.tar.gz"
    ancient.write_bytes(b"old")
    import os
    os.utime(ancient, (0, 0))
    monkeypatch.setattr(database, "client", _Store(fail=True))
    with pytest.raises(HTTPException) as e:
        admin.run_backup(current_user=_OWNER)
    assert e.value.status_code == 503
    assert "without the vector store" in e.value.detail
    assert "could not connect" not in e.value.detail     # the words go to the log only
    assert get_config("last_backup_file", None) == "az_backup_earlier.tar.gz"
    assert ancient.exists()
    partial = [p for p in old.glob("az_backup_*.tar.gz") if p != ancient]
    assert len(partial) == 1 and partial[0].name in e.value.detail
    files = _archive(data_dir, partial[0].name)
    assert DUMP not in files, "a half-written dump was archived"
    assert files["notes.txt"] == b"kept"
    assert ("ERROR", "backup_vector_dump_failed",
            {"error": "RuntimeError: could not connect to the vector database"}) in lines
    assert any(level == "ERROR" and event == "backup_incomplete" for level, event, _ in lines)


def test_the_scheduled_job_records_a_failed_dump_as_a_failed_run(monkeypatch, data_dir, tmp_path):
    import json
    import sys
    import os
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
    import backup_cron
    monkeypatch.setattr(backup_cron, "STATUS_FILE", str(tmp_path / "backup-status.json"))
    monkeypatch.setattr(database, "client", _Store(fail=True))
    assert backup_cron.main() == 1
    status = json.loads((tmp_path / "backup-status.json").read_text(encoding="utf-8"))
    assert status["ok"] is False and "without the vector store" in status["detail"]


def _load(store, script: bytes) -> None:
    """Load a dump the way psql does (the runbook loads it with psql): SQL
    lines as statements, each COPY block's lines to COPY FROM STDIN."""
    lines = script.decode("utf-8").split("\n")
    with store._connection() as conn:
        with conn.cursor() as cur:
            i = 0
            while i < len(lines):
                line = lines[i]
                i += 1
                if not line or line.startswith("--") or line.startswith("\\set"):
                    continue
                if line.startswith("COPY ") and line.endswith("FROM stdin;"):
                    block = []
                    while lines[i] != "\\.":
                        block.append(lines[i] + "\n")
                        i += 1
                    i += 1
                    with cur.copy(line[:-len(" FROM stdin;")] + " FROM STDIN") as copy:
                        copy.write("".join(block))
                    continue
                cur.execute(line)


def test_end_to_end_the_scheduled_archive_puts_the_store_back_whole(
        monkeypatch, data_dir, tmp_path, vector_store):
    """On a real store, through the scheduled job (a process of its own in
    production, which the embedded store's flush could not reach): seed,
    back up, empty the store, load the archive's dump, read it all back."""
    import os
    import sys
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
    import backup_cron
    monkeypatch.setattr(backup_cron, "STATUS_FILE", str(tmp_path / "backup-status.json"))
    gen = vector_store.create_collection("knowledge_base")
    gen.add(ids=["a", "b"], embeddings=[[1.0, 0.0, 0.5], [0.0, 1.0, 0.25]],
            documents=["Returns within thirty days.", "Line one\nline two\ttab \\ slash"],
            metadatas=[{"source": "policy.md", "chunk": 0, "from_file": "true"},
                       {"source": "upload.md", "chunk": 0, "trust": "untrusted"}])
    dept = vector_store.create_collection("kb_restricted")
    dept.add(ids=["r"], embeddings=[[0.5, 0.5, 0.0]], documents=["Restricted."],
             metadatas=[{"source": "r.md"}])
    before = {c.name: c.get(include=["documents", "metadatas", "embeddings"])
              for c in vector_store.list_collections()}
    monkeypatch.setattr(database, "client", vector_store)
    assert backup_cron.main() == 0
    script = _archive(data_dir)[DUMP]
    with vector_store._cursor() as cur:
        cur.execute("TRUNCATE az_vector_records, az_vector_collections")
    assert vector_store.list_collections() == []
    _load(vector_store, script)
    after = {c.name: c.get(include=["documents", "metadatas", "embeddings"])
             for c in vector_store.list_collections()}
    assert set(after) == set(before) == {"knowledge_base", "kb_restricted"}
    for name in before:
        assert after[name]["ids"] == before[name]["ids"]
        assert after[name]["documents"] == before[name]["documents"]
        assert after[name]["metadatas"] == before[name]["metadatas"]
        assert after[name]["embeddings"].tolist() == before[name]["embeddings"].tolist()
