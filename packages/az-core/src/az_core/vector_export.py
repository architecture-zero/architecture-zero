"""Export a chromadb store's records to one JSONL file: the first half of
moving a store to Postgres with pgvector (az_core 1.8.0, 2026-12-01).

WHY TWO HALVES. The backends ran chromadb 0.5.23 embedded until az_core
1.8.0, and the image that runs the new store carries no chromadb at all. So
the old store is read in the OLD image (this file), into a file, and the new
image embeds and writes it (az_core.vector_import). No vector is read here:
every document is embedded again by the embedder the operator names, which
is the point of the move (docs/runbook.md, "Moving the store to Postgres").

RUNS AS A LONE FILE. At the top it imports nothing from az_core and nothing
outside the standard library; chromadb is imported only when a chromadb
export starts, so the old image runs it from a read-only mount with its data
mounted read-only too and no network:

    docker run --rm --network none \\
      -v <the old data folder>:/app/data:ro \\
      -v <a 0700 folder outside any repository>:/export \\
      -v <this file>:/tools/vector_export.py:ro \\
      --entrypoint python <the old backend image> \\
      /tools/vector_export.py --persist-dir /app/data --out /export/vectors.jsonl

WHAT IT READS, through chromadb's public API alone: list_collections, each
collection's name, metadata and count, every id (get(include=[])), then the
records by id a page at a time (get(ids=..., include=["documents",
"metadatas"])). Every collection the store holds, or the ones --collection
names. A collection whose ids do not add up to its count, that repeats an
id, or whose page does not answer the ids it asked for, stops the export:
the file is then removed, never left half written.

THE FILE (format "az-vector-export", version 1), one JSON object per line:

  {"type": "header", "format": ..., "version": 1, "exported_at": ...,
   "source": "chromadb", "chromadb_version": ...}
  {"type": "collection", "name": ..., "metadata": {...} or null, "count": n}
  {"type": "record", "collection": ..., "id": ..., "document": ...,
   "metadata": {...} or null}          (n of these, after their collection)
  {"type": "end", "collections": {name: n, ...}, "records": total}

ids, documents and metadata exactly as the store answered them. A file with
no end line was cut short, and the import refuses it.

FROM POSTGRES TOO (--from-database URL, its password VECTOR_DB_PASSWORD):
the same file from a Postgres store, for the next change of embedder, when
there is no chromadb left to read (the runbook's "Moving a store to another
embedder"). That path imports az_core.vector_store, so it runs in the new
image; it makes no tables and writes nothing. The header's source says
which store the file came from.

THE FILE HOLDS EVERY DOCUMENT'S TEXT. So it is created new (never over an
existing file, never through a link), readable by its owner alone (0600),
refused anywhere inside a git working tree (where a `git add` could take it),
and nothing this prints names a document's text: collection names and counts
only, and an error by its type. Delete it once the import is verified (the
runbook says how).
"""

import argparse
import datetime
import json
import os
import stat
import sys

FORMAT = "az-vector-export"
FORMAT_VERSION = 1
PAGE_SIZE = 500


class ExportError(RuntimeError):
    """The export cannot be made as asked. The message names no document."""


def _in_git_tree(path: str) -> bool:
    """Whether `path` is inside a git working tree: a .git file or folder in
    it or in any folder above it."""
    here = os.path.dirname(os.path.abspath(path))
    while True:
        if os.path.exists(os.path.join(here, ".git")):
            return True
        parent = os.path.dirname(here)
        if parent == here:
            return False
        here = parent


def _inside(path: str, folder: str) -> bool:
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def check_out_path(out: str, persist_dir: str | None = None) -> str:
    """The absolute path the export may be written to, or ExportError: the
    folder must exist, the file must not, and neither a git working tree
    nor the store's own folder (which backups carry) may hold it."""
    if not out:
        raise ExportError("--out names the file to write")
    out = os.path.abspath(out)
    folder = os.path.dirname(out)
    if not os.path.isdir(folder):
        raise ExportError("the folder --out names does not exist")
    if os.path.lexists(out):
        raise ExportError("--out names a file that exists: the export never writes over one")
    if _in_git_tree(out):
        raise ExportError("--out is inside a git working tree; the export holds every "
                          "document's text, so it is written outside any repository")
    if persist_dir and _inside(folder, persist_dir):
        raise ExportError("--out is inside --persist-dir, which backups carry; write it "
                          "to a folder of its own")
    return out


def _open_private(path: str):
    """A new file, owner-only (0600), never an existing file or a link."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)        # whatever the umask
    return os.fdopen(fd, "w", encoding="utf-8", newline="\n")


def _line(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"


def _metadata(meta):
    if meta is None:
        return None
    if not isinstance(meta, dict):
        raise ExportError("the store answered a metadata that is not a mapping")
    return dict(meta)


def export_store(client, out_file, collections=None, page_size: int = PAGE_SIZE,
                 chromadb_version=None, source: str = "chromadb") -> dict:
    """Write every record of `client`'s collections (or those named) to
    `out_file`, an open text file. Returns {name: records written}.

    `client` is chromadb's client or anything with its shape:
    list_collections() -> collections with .name and .metadata, count(), and
    get(ids=None, include=...) -> {"ids", "documents", "metadatas"}."""
    found = {c.name: c for c in client.list_collections()}
    names = sorted(found)
    if collections:
        missing = sorted(set(collections) - set(found))
        if missing:
            raise ExportError("the store holds no collection named " + ", ".join(missing))
        names = sorted(set(collections))
    out_file.write(_line({
        "type": "header", "format": FORMAT, "version": FORMAT_VERSION,
        "exported_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source, "chromadb_version": chromadb_version,
    }))
    counts = {}
    for name in names:
        col = found[name]
        expected = int(col.count())
        out_file.write(_line({"type": "collection", "name": name,
                              "metadata": _metadata(getattr(col, "metadata", None)),
                              "count": expected}))
        # Every id first, then the records by id a page at a time: no reliance
        # on the order an offset pages in.
        ids = list(col.get(include=[]).get("ids") or [])
        for rid in ids:
            if not isinstance(rid, str) or not rid:
                raise ExportError(f"collection {name}: an id that is not a string")
        if len(set(ids)) != len(ids):
            raise ExportError(f"collection {name}: an id came back twice")
        if len(ids) != expected:
            raise ExportError(f"collection {name}: listed {len(ids)} ids, the store "
                              f"counts {expected}")
        for start in range(0, len(ids), page_size):
            want = ids[start:start + page_size]
            page = col.get(ids=want, include=["documents", "metadatas"])
            got = list(page.get("ids") or [])
            docs = page.get("documents")
            metas = page.get("metadatas")
            docs = [None] * len(got) if docs is None else list(docs)
            metas = [None] * len(got) if metas is None else list(metas)
            if len(docs) != len(got) or len(metas) != len(got):
                raise ExportError(f"collection {name}: a page's ids, documents and "
                                  "metadatas differ in length")
            if sorted(got) != sorted(want):
                raise ExportError(f"collection {name}: a page did not answer the ids it "
                                  "was asked for")
            by_id = {rid: (doc, meta) for rid, doc, meta in zip(got, docs, metas)}
            for rid in want:
                doc, meta = by_id[rid]
                if doc is not None and not isinstance(doc, str):
                    raise ExportError(f"collection {name}: a document that is not text")
                out_file.write(_line({"type": "record", "collection": name, "id": rid,
                                      "document": doc, "metadata": _metadata(meta)}))
        counts[name] = len(ids)
    out_file.write(_line({"type": "end", "collections": counts,
                          "records": sum(counts.values())}))
    return counts


def _open_chromadb(persist_dir: str):
    try:
        import chromadb
    except ImportError as e:
        raise ExportError("chromadb is not installed here: run this in the image that "
                          "ran the old store") from e
    if not os.path.isfile(os.path.join(persist_dir, "chroma.sqlite3")):
        raise ExportError("--persist-dir holds no chroma.sqlite3")
    settings = chromadb.Settings(anonymized_telemetry=False, allow_reset=False)
    return chromadb.PersistentClient(path=persist_dir, settings=settings), \
        getattr(chromadb, "__version__", None)


def _open_postgres(url: str):
    """A Postgres vector store, read only as far as this export goes: no
    tables made (a store without them is an error), no row written."""
    try:
        from az_core.vector_store import PgVectorClient
    except ImportError as e:
        raise ExportError("--from-database needs az_core 1.8.0 or later: run it in the "
                          "new backend image") from e
    return PgVectorClient(url, password=os.environ.get("VECTOR_DB_PASSWORD") or None,
                          pool_size=1, application_name="az-vector-export",
                          create_schema=False)


def run(argv=None, client=None, chromadb_version=None) -> int:
    parser = argparse.ArgumentParser(
        prog="vector_export.py",
        description="Export a chromadb store's ids, documents and metadata to JSONL "
                    "(no vectors), for az_core.vector_import.")
    parser.add_argument("--persist-dir", default="/app/data",
                        help="the folder holding chroma.sqlite3 (default /app/data)")
    parser.add_argument("--from-database", default=None, metavar="URL",
                        help="export a Postgres vector store instead (its password: "
                             "VECTOR_DB_PASSWORD); runs in the new image")
    parser.add_argument("--out", required=True,
                        help="the file to write: new, outside any git working tree")
    parser.add_argument("--collection", action="append", default=[],
                        help="export only this collection (repeatable; default all)")
    parser.add_argument("--page-size", type=int, default=PAGE_SIZE)
    args = parser.parse_args(argv)
    if args.page_size < 1:
        parser.error("--page-size is at least 1")
    source = "postgres" if args.from_database else "chromadb"
    pg = None
    try:
        out = check_out_path(args.out,
                             None if args.from_database else os.path.abspath(args.persist_dir))
        if client is None and args.from_database:
            client = pg = _open_postgres(args.from_database)
        elif client is None:
            client, chromadb_version = _open_chromadb(os.path.abspath(args.persist_dir))
        folder_mode = stat.S_IMODE(os.stat(os.path.dirname(out)).st_mode)
        if os.name == "posix" and folder_mode & 0o077:
            print("note: the folder --out names can be read by others; a 0700 folder "
                  "is better for a file that holds every document", file=sys.stderr)
        f = _open_private(out)
    except ExportError as e:
        print(f"export refused: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        # The file could not be made (a permission, a race) or the store not
        # opened: by its type, nothing written.
        print(f"export refused: {type(e).__name__}", file=sys.stderr)
        return 2
    try:
        with f:
            counts = export_store(client, f, args.collection or None, args.page_size,
                                  chromadb_version, source)
            f.flush()
            os.fsync(f.fileno())
    except BaseException as e:
        # Never leave a partial file of documents behind.
        try:
            os.unlink(out)
        except OSError:
            pass
        if isinstance(e, KeyboardInterrupt):
            raise
        # Our own messages, and the vector store's (which never carry its
        # password); anything else by its type, since a driver's message can
        # quote what it was handed.
        said = isinstance(e, ExportError) or type(e).__name__ in (
            "VectorStoreError", "InvalidCollectionError")
        reason = str(e) if said else type(e).__name__
        print(f"export failed, nothing kept: {reason}", file=sys.stderr)
        return 1
    finally:
        if pg is not None:
            pg.close()
    for name, n in counts.items():
        print(f"{name}: {n}")
    print(f"total: {sum(counts.values())} records in {len(counts)} collections -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(run())
