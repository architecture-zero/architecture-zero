"""The vector store: Postgres with pgvector, in the collection shape the
backends were written against.

WHY (2026-12-01). Every backend embedded chromadb 0.5.23 in its own process.
That store's write side kept failing in ways no Python code could see or
repair: vectors lost on an unclean stop while their metadata survived, an
index that refused a search near its own size, a second process that saw a
different index, debris left by a deleted collection, and three CVEs with no
fixed release. The backends carried a maintenance pass, a shutdown flush and
a search retry for those alone. A business runs Postgres; with the pgvector
extension it holds the vectors beside their text and metadata in one row, a
write is one transaction, and every process sees the same rows.

WHAT IT IS. PgVectorClient and Collection, with the methods, filters and
return shapes the backends call, read from chromadb 0.5.23 and kept on
purpose, so each call site keeps its shape:

  client: list_collections, get_collection, get_or_create_collection,
          create_collection, delete_collection; a collection has a name, an
          id (a UUID, new each time a name is created) and metadata.
  get     ids, where, limit, offset, include (documents and metadatas by
          default; embeddings on request, as a 2-D numpy array). Rows come
          back in the order they were first written, not the order asked.
  query   query_embeddings, n_results, where, include (documents,
          metadatas and distances by default). Lists of lists, one per
          query. n_results above the row count returns every row.
  add     an id already stored is skipped: its row stays as it was.
  upsert  a stored id keeps its place; its text and vector are replaced and
          its metadata MERGED: the given keys win, a key not given is kept.
  update  merges metadata the same way; an id not stored is skipped.
  delete  by ids, by where, or both; an id not stored is no error.
  count   rows in the collection.

and chromadb's refusals: an empty or duplicated id list, an empty metadata
dict, a metadata value that is not a str, int, float or bool, a vector whose
width is not the collection's (the first write sets it), a `where` that is
not exactly one operator, and a name outside the rule below.

THE DISTANCE. A query's distances are cosine distance, 1 - cosine
similarity, from 0 (same direction) to 2 (opposite): chromadb's "cosine"
space, so a score computed as 1 - d/2 keeps its meaning. A zero vector has
no direction; Postgres answers NaN for it and this answers 1.0, as
chromadb's index did (the distance of orthogonal vectors).

SEARCH IS EXACT. No approximate index is created on the vectors: a query
reads every row of its collection and orders by distance, ties in write
order. At the sizes this platform runs (tens of thousands of rows) that is
milliseconds, and the same question over the same rows returns the same rows
every time. An index can be added by an operator when a collection grows past
what a scan should read; until then nothing here depends on one.

THE TABLES (created on first use when missing; the role needs to own them,
not to be a superuser):

  az_vector_collections (id uuid, name text unique, metadata jsonb,
                         dimension integer, created_at)
  az_vector_records     (collection_id -> collections ON DELETE CASCADE,
                         id text, seq, document text, metadata jsonb,
                         embedding vector, primary key (collection_id, id))

A record's text, metadata and vector are one row, so a record cannot outlive
its vector, and deleting a collection deletes its rows. The vector column has
no fixed width: each collection keeps the width of its first write and
refuses another, so the width comes from the embedder, never from here.

THE EMBEDDER STAMP (az_core.embedder_stamp says what one holds). Each
collection row keeps, in its own `embedder` column, the stamp of the
embedder that made its vectors: a column and not the collection's metadata,
because that metadata keeps chromadb's rules (scalar values only, set once at
creation) and a stamp holds a probe vector, is written after creation, and
must not be something a caller's metadata can overwrite; and a column rides
the dump and the cascade with its collection. read_embedder and set_embedder
read and write it. A client given a stamp provider also guards every write
of vectors: under the collection's row lock, a collection with no stamp takes
the provider's, and one whose stamp differs from it refuses the write
(EmbedderMismatchError, naming what differs), so vectors of two embedders are
never mixed in one collection without the backend saying it means to.

SQL. Every value - ids, text, metadata, vectors, filter values, the
collection id - is a bound parameter. The only text built here is from fixed
fragments. A collection name is checked against the rule below before it is
used at all, and a metadata key in a filter against _FILTER_KEY, and then it
too travels as a parameter (inside the JSON a filter compares with), never as
SQL. A filter supports what the backends send - equality on a metadata key,
$eq, $and, $or - and refuses any other operator by name.

CONNECTIONS. A small pool, opened lazily: importing this module or building a
client connects nothing. Each call takes one connection for one transaction
and gives it back. A connection that failed is dropped, not reused. The
password, when given apart from the DSN, is passed to the driver alone and
appears in no message this module writes.

Requires psycopg 3 and numpy (the az-core[pgvector] extra names them; a
backend pins its own versions). Imported here only when a client first
connects or a result first carries vectors, so the rest of the package stays
free of both.
"""

import contextlib
import json
import logging
import math
import re
import threading
import time
import uuid

from az_core import embedder_stamp

log = logging.getLogger("az_core.vector_store")

COLLECTIONS_TABLE = "az_vector_collections"
RECORDS_TABLE = "az_vector_records"

# The tables, in creation order. Also written at the top of a dump, so a dump
# restores into an empty database.
SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS az_vector_collections ("
    " id uuid PRIMARY KEY,"
    " name text NOT NULL UNIQUE,"
    " metadata jsonb,"
    " dimension integer CHECK (dimension IS NULL OR dimension BETWEEN 1 AND 16000),"
    " created_at timestamptz NOT NULL DEFAULT now(),"
    " embedder jsonb)",
    # The embedder stamp's column (az_core 1.8.0): added to a table made
    # before it, so a store, or a dump, from then still opens.
    "ALTER TABLE az_vector_collections ADD COLUMN IF NOT EXISTS embedder jsonb",
    "CREATE TABLE IF NOT EXISTS az_vector_records ("
    " collection_id uuid NOT NULL REFERENCES az_vector_collections (id) ON DELETE CASCADE,"
    " id text NOT NULL,"
    " seq bigint GENERATED ALWAYS AS IDENTITY,"
    " document text,"
    " metadata jsonb,"
    " embedding vector NOT NULL,"
    " PRIMARY KEY (collection_id, id))",
    "CREATE INDEX IF NOT EXISTS az_vector_records_seq"
    " ON az_vector_records (collection_id, seq)",
)

# chromadb's own rule for a collection name, kept on purpose: the backends'
# department-name check (department_name_refusal) is written against it, and
# a name the old store refused is still refused, so no department name means
# something different after the move. 3 to 63 characters; letters, digits,
# underscores, hyphens and periods; starts and ends with a letter or digit;
# no two periods in a row; not an IPv4 address.
_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*[a-zA-Z0-9]$")
_IPV4 = re.compile(r"^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$")

# A metadata key a filter may name: what the backends' keys look like
# (source, from_file, entry_date, pii_flagged ...). Not a SQL safety measure -
# the key travels inside a bound JSON parameter - but a refusal of anything
# shaped like an operator or a path, so a filter means exactly one key.
#
# FILTER_KEY_MAX is the longest key a filter may name, and part of this
# module's contract since 1.8.3: a backend that builds keys from outside
# names (a group's name, say) cuts them to it by importing it, where one
# used to copy the number out of the pattern below. Decided 2026-12-13: the
# limit stays 64 (ample for a key, and a bounded key keeps a filter small);
# what changed is that it is named.
FILTER_KEY_MAX = 64
_FILTER_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,%d}$" % (FILTER_KEY_MAX - 1))

# Longer ids are refused rather than left to the primary key's index, whose
# entry limit (about 2.7 KB) would refuse them with an error naming none of
# this. Every id the backends write is a 32-character hash or a caller's
# short name.
MAX_ID_LENGTH = 512
# pgvector's own ceiling for the vector type.
MAX_DIMENSION = 16000

_GET_INCLUDE = ("documents", "metadatas", "embeddings")
_QUERY_INCLUDE = ("documents", "metadatas", "embeddings", "distances")

# A connection idle this long is checked with one round trip before it is
# handed out again: the database may have restarted behind it.
_IDLE_CHECK_SECONDS = 30.0


class VectorStoreError(RuntimeError):
    """The store cannot do what it was asked for a reason that is not the
    caller's input: the database is unreachable, the pool is exhausted, the
    extension is missing."""


class InvalidCollectionError(ValueError):
    """A collection that does not exist (or no longer does)."""


class UniqueConstraintError(ValueError):
    """create_collection on a name that exists."""


class DuplicateIDError(ValueError):
    """The same id twice in one call."""


class InvalidDimensionError(ValueError):
    """A vector whose width is not its collection's."""


class EmbedderMismatchError(VectorStoreError):
    """A write of vectors from an embedder that is not the one the
    collection's stamp names. The message names the collection and what
    differs (az_core.embedder_stamp.differences), never a vector."""


def check_collection_name(name) -> None:
    """Raise ValueError when `name` is not a collection name the store takes
    (the rule above). The message quotes the rule, never the name."""
    msg = ("Expected collection name that (1) contains 3-63 characters, "
           "(2) starts and ends with an alphanumeric character, (3) otherwise "
           "contains only alphanumeric characters, underscores, hyphens or "
           "periods, (4) contains no two consecutive periods (..) and (5) is "
           "not a valid IPv4 address")
    if not isinstance(name, str) or not 3 <= len(name) <= 63:
        raise ValueError(msg)
    if not _NAME.match(name) or ".." in name or _IPV4.match(name):
        raise ValueError(msg)


# -- input checks --------------------------------------------------------------


def _check_ids(ids, op: str) -> list:
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, (list, tuple)) or not ids:
        raise ValueError(f"Expected IDs to be a non-empty list in {op}.")
    out = []
    for i in ids:
        if not isinstance(i, str) or not i:
            raise ValueError(f"Expected each ID to be a non-empty str in {op}.")
        if len(i) > MAX_ID_LENGTH:
            raise ValueError(f"Expected each ID to be at most {MAX_ID_LENGTH} "
                             f"characters in {op}.")
        if "\x00" in i:
            raise ValueError(f"Expected IDs to hold no NUL character in {op}.")
        out.append(i)
    if len(set(out)) != len(out):
        raise DuplicateIDError(f"Expected IDs to be unique in {op}.")
    return out


def _check_scalar(value, op: str, allow_none: bool = False):
    if value is None and allow_none:
        return
    if isinstance(value, bool) or isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Expected metadata values to be finite numbers in {op}.")
        return
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError(f"Expected metadata values to hold no NUL character in {op}.")
        return
    raise ValueError("Expected metadata value to be a str, int, float or bool, "
                     f"got {type(value).__name__} in {op}.")


def _check_metadata(meta, op: str):
    """A metadata dict as chromadb took one: None, or a non-empty dict of
    str keys to str, int, float or bool values."""
    if meta is None:
        return None
    if not isinstance(meta, dict):
        raise ValueError(f"Expected metadata to be a dict or None in {op}.")
    if not meta:
        raise ValueError(f"Expected metadata to be a non-empty dict in {op}.")
    for key, value in meta.items():
        if not isinstance(key, str):
            raise ValueError(f"Expected metadata keys to be str in {op}.")
        if "\x00" in key:
            raise ValueError(f"Expected metadata keys to hold no NUL character in {op}.")
        _check_scalar(value, op)
    return meta


def _check_document(doc, op: str):
    if doc is None:
        return None
    if not isinstance(doc, str):
        raise ValueError(f"Expected documents to be str in {op}.")
    if "\x00" in doc:
        # Postgres text cannot hold one; said here rather than as the
        # driver's error. The backends strip NUL before they chunk.
        raise ValueError(f"Expected documents to hold no NUL character in {op}.")
    return doc


def _check_vector(vec, op: str) -> list:
    if hasattr(vec, "tolist"):
        vec = vec.tolist()
    if not isinstance(vec, (list, tuple)) or not vec:
        raise ValueError(f"Expected each embedding to be a non-empty list of numbers in {op}.")
    out = []
    for x in vec:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            raise ValueError(f"Expected embeddings to hold numbers in {op}.")
        x = float(x)
        if not math.isfinite(x):
            raise ValueError(f"Expected embeddings to hold finite numbers in {op}.")
        out.append(x)
    if len(out) > MAX_DIMENSION:
        raise InvalidDimensionError(
            f"Embedding dimension {len(out)} exceeds the store's {MAX_DIMENSION} in {op}.")
    return out


def _check_vectors(vectors, count: int, op: str) -> list:
    if hasattr(vectors, "tolist"):
        vectors = vectors.tolist()
    if not isinstance(vectors, (list, tuple)) or len(vectors) != count:
        raise ValueError(f"Expected one embedding per ID in {op}.")
    out = [_check_vector(v, op) for v in vectors]
    widths = {len(v) for v in out}
    if len(widths) > 1:
        raise InvalidDimensionError(f"Embeddings of different widths in one {op}.")
    return out


def _check_list(values, count: int, what: str, op: str) -> list:
    if not isinstance(values, (list, tuple)) or len(values) != count:
        raise ValueError(f"Expected one {what} per ID in {op}.")
    return list(values)


def check_records(ids, metadatas=None, documents=None) -> None:
    """Raise ValueError when these records could not be written, for the
    same reasons a write refuses them (ids, metadata values, text), without
    a database. For a caller that removes a stored row before it writes its
    replacement: asked first, a refusal leaves the stored row where it is."""
    ids = _check_ids(ids, "write")
    if metadatas is not None:
        for m in _check_list(metadatas, len(ids), "metadata", "write"):
            _check_metadata(m, "write")
    if documents is not None:
        for d in _check_list(documents, len(ids), "document", "write"):
            _check_document(d, "write")


def _check_include(include, default, allowed, op: str) -> tuple:
    if include is None:
        return tuple(default)
    if isinstance(include, str) or not isinstance(include, (list, tuple)):
        raise ValueError(f"Expected include to be a list in {op}.")
    for item in include:
        if item not in allowed:
            raise ValueError(f"Include item cannot be one of {item!r} in {op}.")
    return tuple(include)


def _check_filter_key(key) -> None:
    if not isinstance(key, str) or not _FILTER_KEY.match(key):
        raise ValueError("Expected a where key of letters, digits, '_', '.' or '-' "
                         f"(at most {FILTER_KEY_MAX}, not starting with '$' or a digit)")


def _compile_where(where):
    """(sql, params) for a chromadb-shaped `where`. The SQL is fixed text;
    every key and value is inside a bound JSON parameter."""
    if not isinstance(where, dict) or len(where) != 1:
        raise ValueError("Expected where to have exactly one operator")
    (key, value), = where.items()
    if key in ("$and", "$or"):
        if not isinstance(value, list) or len(value) < 2:
            raise ValueError(f"Expected where value for {key} to be a list with "
                             "at least two where expressions")
        parts = [_compile_where(w) for w in value]
        joiner = " AND " if key == "$and" else " OR "
        sql = "(" + joiner.join(p[0] for p in parts) + ")"
        return sql, [x for p in parts for x in p[1]]
    if isinstance(key, str) and key.startswith("$"):
        raise ValueError(f"where operator {key} is not supported by this store")
    _check_filter_key(key)
    if isinstance(value, dict):
        if set(value) != {"$eq"}:
            raise ValueError("where supports equality ($eq), $and and $or only")
        value = value["$eq"]
    _check_scalar(value, "where")
    return "metadata @> %s::jsonb", [json.dumps({key: value})]


# -- results -------------------------------------------------------------------


def _array(rows):
    import numpy as np
    if not rows:
        return np.array([], dtype=np.float64)
    return np.array(rows, dtype=np.float64)


def _distance(value) -> float:
    d = float(value)
    return 1.0 if math.isnan(d) else d


class Collection:
    """One collection, as chromadb's Collection was used. Holds its client,
    its id, its name, the metadata it was created with and its embedder
    stamp as read with it (`embedder`, None when it has none); every call
    reads the database, so two handles to one collection see the same rows."""

    def __init__(self, client: "PgVectorClient", cid, name: str, metadata=None, embedder=None):
        self._client = client
        self.id = cid if isinstance(cid, uuid.UUID) else uuid.UUID(str(cid))
        self.name = name
        self.metadata = metadata
        self.embedder = embedder

    def __repr__(self) -> str:
        return f"Collection(name={self.name})"

    # -- the collection row ----------------------------------------------------

    def _row(self, cur, lock: bool):
        """(width, embedder stamp) of the collection, each None until set,
        with its row locked for the transaction when `lock`: writers to one
        collection take turns, and a delete_collection waits for them. A
        handle whose collection is gone raises, as chromadb's did."""
        if lock:
            cur.execute("SELECT dimension, embedder FROM az_vector_collections"
                        " WHERE id = %s FOR UPDATE", (self.id,))
        else:
            cur.execute("SELECT dimension, embedder FROM az_vector_collections WHERE id = %s",
                        (self.id,))
        row = cur.fetchone()
        if row is None:
            raise InvalidCollectionError(f"Collection {self.name} does not exist.")
        return row[0], row[1]

    def _dimension(self, cur, lock: bool):
        """The collection's width (None before its first write); see _row."""
        return self._row(cur, lock)[0]

    def _write_row(self, cur, op: str):
        """The collection row for a write of vectors, locked, with the
        embedder guard applied (the module docstring, THE EMBEDDER STAMP):
        a stamp from the client's provider is written where there is none,
        and refused where the stored one differs. Returns the width."""
        width, stored = self._row(cur, lock=True)
        provider = self._client._stamp_provider
        live = provider() if provider is not None else None
        if live is None:
            return width
        if stored is None:
            embedder_stamp.check(live)
            cur.execute("UPDATE az_vector_collections SET embedder = %s::jsonb WHERE id = %s",
                        (json.dumps(live), self.id))
            self.embedder = live
            return width
        problems = self._client._stamp_check(stored, live)
        if problems:
            raise self._mismatch(stored, live, problems, op)
        return width

    def _mismatch(self, stored, live, problems, op: str) -> "EmbedderMismatchError":
        return EmbedderMismatchError(
            f"collection {self.name} was embedded by {embedder_stamp.label(stored)} and "
            f"this write by {embedder_stamp.label(live)} ({'; '.join(problems)}): "
            f"the {op} is refused so the two are not mixed")

    # -- the embedder stamp ------------------------------------------------------

    def check_embedder(self) -> None:
        """Raise EmbedderMismatchError when this client's guard would refuse a
        write of vectors to this collection now, writing nothing. For a
        caller that removes stored rows before it writes their replacements:
        asked first, a refusal leaves them where they are (check_records is
        the same for the store's other refusals)."""
        provider = self._client._stamp_provider
        live = provider() if provider is not None else None
        if live is None:
            return
        stored = self.read_embedder()
        if stored is None:
            return
        problems = self._client._stamp_check(stored, live)
        if problems:
            raise self._mismatch(stored, live, problems, "write")

    def read_embedder(self):
        """The collection's embedder stamp as stored now, or None."""
        with self._client._cursor() as cur:
            stamp = self._row(cur, lock=False)[1]
        self.embedder = stamp
        return stamp

    def set_embedder(self, stamp, replace: bool = False):
        """Stamp the collection with `stamp` (az_core.embedder_stamp's shape,
        checked) when it has none, or over the one it has when `replace`.
        Returns the stamp stored after the call, so a caller that did not
        replace compares it with its own. Under the row lock, so it cannot
        cross a guarded write."""
        embedder_stamp.check(stamp)
        with self._client._cursor() as cur:
            stored = self._row(cur, lock=True)[1]
            if stored is None or replace:
                cur.execute("UPDATE az_vector_collections SET embedder = %s::jsonb"
                            " WHERE id = %s", (json.dumps(stamp), self.id))
                stored = stamp
        self.embedder = stored
        return stored

    def _settle_dimension(self, cur, current, width: int, op: str) -> int:
        if current is None:
            cur.execute("UPDATE az_vector_collections SET dimension = %s WHERE id = %s",
                        (width, self.id))
            return width
        if width != current:
            raise InvalidDimensionError(
                f"Embedding dimension {width} does not match collection "
                f"dimensionality {current} in {op}.")
        return current

    # -- reads -------------------------------------------------------------------

    def count(self) -> int:
        with self._client._cursor() as cur:
            self._dimension(cur, lock=False)
            cur.execute("SELECT count(*) FROM az_vector_records WHERE collection_id = %s",
                        (self.id,))
            return int(cur.fetchone()[0])

    def get(self, ids=None, where=None, limit=None, offset=None, include=None) -> dict:
        include = _check_include(include, ("documents", "metadatas"), _GET_INCLUDE, "get")
        if ids is not None:
            ids = _check_ids(ids, "get")
        for name, value in (("limit", limit), ("offset", offset)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                      or value < 0):
                raise ValueError(f"Expected {name} to be a non-negative int in get.")
        cols = ["id"]
        cols += ["document"] if "documents" in include else []
        cols += ["metadata"] if "metadatas" in include else []
        cols += ["embedding::real[]"] if "embeddings" in include else []
        sql = f"SELECT {', '.join(cols)} FROM az_vector_records WHERE collection_id = %s"
        params: list = [self.id]
        if ids is not None:
            sql += " AND id = ANY(%s)"
            params.append(ids)
        if where:
            clause, more = _compile_where(where)
            sql += " AND " + clause
            params += more
        sql += " ORDER BY seq"
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        if offset is not None:
            sql += " OFFSET %s"
            params.append(offset)
        with self._client._cursor() as cur:
            self._dimension(cur, lock=False)
            cur.execute(sql, params)
            rows = cur.fetchall()
        at = 1
        out = {"ids": [r[0] for r in rows], "embeddings": None, "documents": None,
               "uris": None, "data": None, "metadatas": None, "included": list(include)}
        if "documents" in include:
            out["documents"] = [r[at] for r in rows]
            at += 1
        if "metadatas" in include:
            out["metadatas"] = [r[at] for r in rows]
            at += 1
        if "embeddings" in include:
            out["embeddings"] = _array([r[at] for r in rows])
        return out

    def query(self, query_embeddings, n_results: int = 10, where=None, include=None) -> dict:
        include = _check_include(include, ("metadatas", "documents", "distances"),
                                 _QUERY_INCLUDE, "query")
        if hasattr(query_embeddings, "tolist"):
            query_embeddings = query_embeddings.tolist()
        if not isinstance(query_embeddings, (list, tuple)) or not query_embeddings:
            raise ValueError("Expected query_embeddings to be a non-empty list in query.")
        queries = [_check_vector(q, "query") for q in query_embeddings]
        if isinstance(n_results, bool) or not isinstance(n_results, int) or n_results < 1:
            raise ValueError("Expected n_results to be a positive int in query.")
        filter_sql, filter_params = ("", [])
        if where:
            clause, filter_params = _compile_where(where)
            filter_sql = " AND " + clause
        cols = ["id", "distance"]
        cols += ["document"] if "documents" in include else []
        cols += ["metadata"] if "metadatas" in include else []
        cols += ["embedding::real[]"] if "embeddings" in include else []
        # Exact: every row of the collection is compared. The raw distance is
        # NaN for a zero vector; read as 1.0 (see the module docstring).
        sql = (f"SELECT {', '.join(cols)} FROM ("
               "SELECT id, seq, document, metadata, embedding,"
               " CASE WHEN d = 'NaN'::float8 THEN 1.0::float8 ELSE d END AS distance"
               " FROM (SELECT id, seq, document, metadata, embedding,"
               " (embedding <=> %s::float8[]::vector)::float8 AS d"
               " FROM az_vector_records WHERE collection_id = %s" + filter_sql + ") AS raw"
               ") AS scored ORDER BY distance, seq LIMIT %s")
        out = {"ids": [], "embeddings": [] if "embeddings" in include else None,
               "documents": [] if "documents" in include else None,
               "uris": None, "data": None,
               "metadatas": [] if "metadatas" in include else None,
               "distances": [] if "distances" in include else None,
               "included": list(include)}
        with self._client._cursor() as cur:
            width = self._dimension(cur, lock=False)
            for q in queries:
                rows = []
                if width is not None:
                    if len(q) != width:
                        raise InvalidDimensionError(
                            f"Embedding dimension {len(q)} does not match collection "
                            f"dimensionality {width} in query.")
                    cur.execute(sql, [q, self.id, *filter_params, n_results])
                    rows = cur.fetchall()
                at = 2
                out["ids"].append([r[0] for r in rows])
                if out["distances"] is not None:
                    out["distances"].append([_distance(r[1]) for r in rows])
                if out["documents"] is not None:
                    out["documents"].append([r[at] for r in rows])
                    at += 1
                if out["metadatas"] is not None:
                    out["metadatas"].append([r[at] for r in rows])
                    at += 1
                if out["embeddings"] is not None:
                    out["embeddings"].append(_array([r[at] for r in rows]))
        return out

    # -- writes ------------------------------------------------------------------

    def _rows(self, op, ids, embeddings, metadatas, documents):
        ids = _check_ids(ids, op)
        if embeddings is None:
            raise ValueError(f"Expected embeddings in {op}: this store computes none.")
        vectors = _check_vectors(embeddings, len(ids), op)
        metas = ([None] * len(ids) if metadatas is None
                 else [_check_metadata(m, op) for m in _check_list(metadatas, len(ids), "metadata", op)])
        docs = ([None] * len(ids) if documents is None
                else [_check_document(d, op) for d in _check_list(documents, len(ids), "document", op)])
        return ids, vectors, metas, docs

    def add(self, ids, embeddings=None, metadatas=None, documents=None) -> None:
        ids, vectors, metas, docs = self._rows("add", ids, embeddings, metadatas, documents)
        with self._client._cursor() as cur:
            width = self._write_row(cur, "add")
            self._settle_dimension(cur, width, len(vectors[0]), "add")
            cur.executemany(
                "INSERT INTO az_vector_records (collection_id, id, document, metadata, embedding)"
                " VALUES (%s, %s, %s, %s::jsonb, %s::float8[]::vector)"
                " ON CONFLICT (collection_id, id) DO NOTHING",
                [(self.id, i, d, None if m is None else json.dumps(m), v)
                 for i, v, m, d in zip(ids, vectors, metas, docs)])

    def upsert(self, ids, embeddings=None, metadatas=None, documents=None) -> None:
        ids, vectors, metas, docs = self._rows("upsert", ids, embeddings, metadatas, documents)
        keep_document = documents is None
        with self._client._cursor() as cur:
            width = self._write_row(cur, "upsert")
            self._settle_dimension(cur, width, len(vectors[0]), "upsert")
            cur.executemany(
                "INSERT INTO az_vector_records AS r (collection_id, id, document, metadata, embedding)"
                " VALUES (%s, %s, %s, %s::jsonb, %s::float8[]::vector)"
                " ON CONFLICT (collection_id, id) DO UPDATE SET"
                " document = CASE WHEN %s THEN r.document ELSE EXCLUDED.document END,"
                " metadata = CASE WHEN EXCLUDED.metadata IS NULL THEN r.metadata"
                "  ELSE COALESCE(r.metadata, '{}'::jsonb) || EXCLUDED.metadata END,"
                " embedding = EXCLUDED.embedding",
                [(self.id, i, d, None if m is None else json.dumps(m), v, keep_document)
                 for i, v, m, d in zip(ids, vectors, metas, docs)])

    def update(self, ids, embeddings=None, metadatas=None, documents=None) -> None:
        ids = _check_ids(ids, "update")
        if embeddings is None and metadatas is None and documents is None:
            raise ValueError("Expected embeddings, metadatas or documents in update.")
        vectors = (None if embeddings is None
                   else _check_vectors(embeddings, len(ids), "update"))
        metas = (None if metadatas is None
                 else [_check_metadata(m, "update")
                       for m in _check_list(metadatas, len(ids), "metadata", "update")])
        docs = (None if documents is None
                else [_check_document(d, "update")
                      for d in _check_list(documents, len(ids), "document", "update")])
        with self._client._cursor() as cur:
            # Vectors take the embedder guard; a metadata or text update
            # writes no vector and only takes the lock.
            if vectors is not None:
                width = self._write_row(cur, "update")
                self._settle_dimension(cur, width, len(vectors[0]), "update")
            else:
                self._dimension(cur, lock=True)
            cur.executemany(
                "UPDATE az_vector_records AS r SET"
                " metadata = CASE WHEN %(m)s::jsonb IS NULL THEN r.metadata"
                "  ELSE COALESCE(r.metadata, '{}'::jsonb) || %(m)s::jsonb END,"
                " document = CASE WHEN %(set_doc)s THEN %(d)s ELSE r.document END,"
                " embedding = CASE WHEN %(set_vec)s THEN %(v)s::float8[]::vector"
                "  ELSE r.embedding END"
                " WHERE r.collection_id = %(c)s AND r.id = %(i)s",
                [{"m": None if metas is None or metas[n] is None else json.dumps(metas[n]),
                  "set_doc": docs is not None, "d": None if docs is None else docs[n],
                  "set_vec": vectors is not None,
                  "v": None if vectors is None else vectors[n],
                  "c": self.id, "i": i}
                 for n, i in enumerate(ids)])

    def delete(self, ids=None, where=None) -> None:
        if ids is None and not where:
            raise ValueError("Expected ids or where in delete: a collection is never "
                             "emptied by a delete with neither.")
        sql = "DELETE FROM az_vector_records WHERE collection_id = %s"
        params: list = [self.id]
        if ids is not None:
            sql += " AND id = ANY(%s)"
            params.append(_check_ids(ids, "delete"))
        if where:
            clause, more = _compile_where(where)
            sql += " AND " + clause
            params += more
        with self._client._cursor() as cur:
            self._dimension(cur, lock=True)
            cur.execute(sql, params)


class PgVectorClient:
    """The store's client: collections by name, over a small connection pool.

    dsn: a libpq connection string or postgresql:// URL. password: given
    apart from the DSN so the DSN can be logged and kept in plain config; it
    overrides a password inside the DSN. Nothing connects until the first
    call.

    stamp_provider: a callable answering the stamp of the embedder this
    process writes vectors with (az_core.embedder_stamp.make), or None when
    it does not know it yet. Called inside a write's transaction, under the
    collection's row lock, so it must answer from memory, never by asking an
    embedder. stamp_check(stored, live) -> the differences that refuse a
    write ([] lets it through); embedder_stamp.differences by default. With
    no provider, no write is guarded or stamped by this client.

    create_schema: False for a caller that must not change the database
    (a dry run): the tables are then never made, and a database without them
    raises at the first call."""

    def __init__(self, dsn: str, *, password: str | None = None, pool_size: int = 8,
                 connect_timeout: int = 10, acquire_timeout: float = 30.0,
                 statement_timeout_ms: int = 120000, lock_timeout_ms: int = 30000,
                 application_name: str = "az-vector-store", stamp_provider=None,
                 stamp_check=None, create_schema: bool = True):
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("a vector store needs a connection string")
        if pool_size < 1:
            raise ValueError("pool_size must be at least 1")
        self._stamp_provider = stamp_provider
        self._stamp_check = stamp_check or embedder_stamp.differences
        self._create_schema = bool(create_schema)
        self._dsn = dsn
        self._password = password or None
        self._connect_timeout = int(connect_timeout)
        self._acquire_timeout = float(acquire_timeout)
        self._options = (f"-c statement_timeout={int(statement_timeout_ms)}"
                         f" -c lock_timeout={int(lock_timeout_ms)}")
        self._application_name = application_name
        self._slots = threading.BoundedSemaphore(pool_size)
        self._idle: list = []          # (connection, last used), newest last
        self._lock = threading.Lock()
        self._schema_lock = threading.Lock()
        self._schema_ready = False

    # -- connections -------------------------------------------------------------

    def _connect(self):
        try:
            import psycopg
        except ImportError as e:
            raise VectorStoreError(
                "the vector store needs psycopg 3 (pip install 'az-core[pgvector]')") from e
        # TCP keepalives and a user timeout, so a socket to a database that
        # went away without closing it is found dead in tens of seconds, not
        # at the kernel's default of minutes; and one fixed text encoding.
        kwargs = {"autocommit": True, "connect_timeout": self._connect_timeout,
                  "application_name": self._application_name, "options": self._options,
                  "client_encoding": "UTF8", "keepalives": 1, "keepalives_idle": 30,
                  "keepalives_interval": 10, "keepalives_count": 3,
                  "tcp_user_timeout": 60000}
        if self._password is not None:
            kwargs["password"] = self._password
        try:
            return psycopg.connect(self._dsn, **kwargs)
        except Exception as e:
            # The driver's reason is kept (refused, timed out, the password
            # rejected), but never a secret: libpq quotes the piece of a
            # connection string it could not parse, and that piece can be the
            # password (a bad percent-escape in a URL's userinfo does it). So
            # every form of the password is left out of what is raised.
            reason = self._redact(f"{type(e).__name__}: {e}")
        # Raised here, outside the except, so the original exception is not
        # even attached (__context__) for an error reporter to print.
        raise VectorStoreError("the vector store's database could not be reached: " + reason)

    def _redact(self, text: str) -> str:
        """`text` with every form of the password this client was given
        replaced by ***: the password argument, the password in a URL's
        userinfo (the user name stays, it is what an operator checks first)
        or query string, and a key=value connection string's password."""
        secrets = [s for s in (self._password,) if s]
        userinfo = re.search(r"://([^@/?#]*)@", self._dsn)
        if userinfo and ":" in userinfo.group(1):
            secrets.append(userinfo.group(1).split(":", 1)[1])
        secrets += re.findall(r"[?&]password=([^&#]*)", self._dsn)
        kv = re.search(r"(?:^|\s)password\s*=\s*(\S+)", self._dsn)
        if kv:
            secrets.append(kv.group(1).strip("'\""))
        for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
            text = text.replace(secret, "***")
        return text

    def _take(self):
        while True:
            with self._lock:
                if not self._idle:
                    break
                conn, last = self._idle.pop()
            # Checked outside the lock: a round trip to a database that has
            # gone quiet must not hold every other caller's take and give-back.
            if conn.closed or conn.broken:
                continue
            if time.monotonic() - last > _IDLE_CHECK_SECONDS:
                try:
                    conn.execute("SELECT 1")
                except Exception:
                    _close_quietly(conn)
                    continue
            return conn
        return self._connect()

    def _give_back(self, conn) -> None:
        try:
            import psycopg
            whole = (not conn.closed and not conn.broken
                     and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE)
        except Exception:
            whole = False
        if not whole:
            _close_quietly(conn)
            return
        with self._lock:
            self._idle.append((conn, time.monotonic()))

    @contextlib.contextmanager
    def _connection(self):
        if not self._slots.acquire(timeout=self._acquire_timeout):
            raise VectorStoreError("the vector store's connection pool stayed full "
                                   f"for {self._acquire_timeout:.0f} s")
        conn = None
        try:
            conn = self._take()
            self._ensure_schema(conn)
            yield conn
        finally:
            # Back to the pool only when it is whole and idle: a dropped
            # socket or a transaction left open closes it instead
            # (_give_back), so a refused call (bad input, a rolled-back
            # write) costs no connection, and a broken one is never reused.
            if conn is not None:
                self._give_back(conn)
            self._slots.release()

    @contextlib.contextmanager
    def _cursor(self):
        """One transaction on one connection: committed when the block ends,
        rolled back when it raises."""
        with self._connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    yield cur

    def _ensure_schema(self, conn) -> None:
        if self._schema_ready or not self._create_schema:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            import psycopg
            with conn.transaction():
                # One process creates the tables at a time; a second waits
                # here and then finds them.
                conn.execute("SELECT pg_advisory_xact_lock(hashtext('az_vector_store_schema'))")
                if conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'").fetchone() is None:
                    try:
                        with conn.transaction():
                            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
                    except psycopg.errors.InsufficientPrivilege as e:
                        raise VectorStoreError(
                            "the pgvector extension is not installed in this database, "
                            "and this role may not install it: a superuser runs "
                            "CREATE EXTENSION vector once") from e
                for stmt in SCHEMA_SQL:
                    conn.execute(stmt)
            self._schema_ready = True

    def close(self) -> None:
        """Close every idle connection. Calls after this connect again."""
        with self._lock:
            idle, self._idle = self._idle, []
        for conn, _ in idle:
            _close_quietly(conn)

    def describe(self) -> dict:
        """Where this client connects, for a log line: host, port, database
        and user, never the password."""
        try:
            from psycopg.conninfo import conninfo_to_dict
            parts = conninfo_to_dict(self._dsn)
        except Exception:
            return {}
        return {k: parts.get(k) for k in ("host", "port", "dbname", "user") if parts.get(k)}

    # -- collections -------------------------------------------------------------

    def list_collections(self) -> list:
        with self._cursor() as cur:
            cur.execute("SELECT id, name, metadata, embedder FROM az_vector_collections"
                        " ORDER BY created_at, name")
            return [Collection(self, *row) for row in cur.fetchall()]

    def get_collection(self, name: str) -> Collection:
        check_collection_name(name)
        with self._cursor() as cur:
            cur.execute("SELECT id, name, metadata, embedder FROM az_vector_collections"
                        " WHERE name = %s", (name,))
            row = cur.fetchone()
        if row is None:
            raise InvalidCollectionError(f"Collection {name} does not exist.")
        return Collection(self, *row)

    def get_or_create_collection(self, name: str, metadata=None) -> Collection:
        """The collection named `name`, made when there is none. The metadata
        is stored only when it makes one; an existing collection keeps its
        own (as chromadb did)."""
        check_collection_name(name)
        meta = _check_metadata(metadata, "get_or_create_collection")
        with self._cursor() as cur:
            cur.execute("INSERT INTO az_vector_collections (id, name, metadata)"
                        " VALUES (%s, %s, %s::jsonb) ON CONFLICT (name) DO NOTHING",
                        (uuid.uuid4(), name, None if meta is None else json.dumps(meta)))
            cur.execute("SELECT id, name, metadata, embedder FROM az_vector_collections"
                        " WHERE name = %s", (name,))
            row = cur.fetchone()
        return Collection(self, *row)

    def create_collection(self, name: str, metadata=None) -> Collection:
        check_collection_name(name)
        meta = _check_metadata(metadata, "create_collection")
        with self._cursor() as cur:
            cur.execute("INSERT INTO az_vector_collections (id, name, metadata)"
                        " VALUES (%s, %s, %s::jsonb) ON CONFLICT (name) DO NOTHING"
                        " RETURNING id, name, metadata, embedder",
                        (uuid.uuid4(), name, None if meta is None else json.dumps(meta)))
            row = cur.fetchone()
        if row is None:
            raise UniqueConstraintError(f"Collection {name} already exists")
        return Collection(self, *row)

    def delete_collection(self, name: str) -> None:
        """The collection and every row in it, in one transaction."""
        check_collection_name(name)
        with self._cursor() as cur:
            cur.execute("DELETE FROM az_vector_collections WHERE name = %s RETURNING id",
                        (name,))
            if cur.fetchone() is None:
                raise InvalidCollectionError(f"Collection {name} does not exist.")

    def summary(self) -> dict:
        """{name: {"records": n, "dimension": d, "embedder": label or None}}
        for every collection, in one read: what a boot logs about the store
        (the stamp by its label, never its probe)."""
        with self._cursor() as cur:
            cur.execute("SELECT c.name, c.dimension, c.embedder, count(r.id)"
                        " FROM az_vector_collections c"
                        " LEFT JOIN az_vector_records r ON r.collection_id = c.id"
                        " GROUP BY c.id, c.name, c.dimension ORDER BY c.name")
            return {name: {"records": int(n), "dimension": dim,
                           "embedder": None if stamp is None else embedder_stamp.label(stamp)}
                    for name, dim, stamp, n in cur.fetchall()}

    def embedder_stamps(self) -> dict:
        """{name: stamp or None} for every collection, in one read."""
        with self._cursor() as cur:
            cur.execute("SELECT name, embedder FROM az_vector_collections ORDER BY name")
            return dict(cur.fetchall())

    # -- the backup's dump -------------------------------------------------------

    def dump(self, out) -> dict:
        """Write the whole store to `out` (a binary file) as a psql script that
        puts it back: the tables made when missing, emptied, then every
        collection and every row loaded in one transaction.

        One consistent snapshot: the read runs in a REPEATABLE READ, READ ONLY
        transaction, so a write that lands while the dump runs is wholly in
        it or wholly out, in both tables. Load it with psql as the role the
        backend signs in as (docs/runbook.md, "Restoring a backup"). Returns
        the counts written."""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        head = [
            "-- Architecture Zero vector store dump, format 2, taken " + stamp,
            "-- Load with psql as the backend's role; it REPLACES the store's content.",
            "\\set ON_ERROR_STOP on",
            "SET client_encoding = 'UTF8';",
            "BEGIN;",
            "CREATE EXTENSION IF NOT EXISTS vector;",
            *[stmt + ";" for stmt in SCHEMA_SQL],
            "TRUNCATE az_vector_records, az_vector_collections;",
        ]
        counts = {"collections": 0, "records": 0}
        with self._connection() as conn:
            with conn.transaction():
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                conn.execute("SET LOCAL statement_timeout = 0")
                counts["collections"] = conn.execute(
                    "SELECT count(*) FROM az_vector_collections").fetchone()[0]
                counts["records"] = conn.execute(
                    "SELECT count(*) FROM az_vector_records").fetchone()[0]
                out.write(("\n".join(head) + "\n").encode("utf-8"))
                for table, cols, select in (
                        ("az_vector_collections",
                         "id, name, metadata, dimension, created_at, embedder",
                         "SELECT id, name, metadata, dimension, created_at, embedder"
                         " FROM az_vector_collections ORDER BY created_at, name"),
                        ("az_vector_records", "collection_id, id, document, metadata, embedding",
                         "SELECT collection_id, id, document, metadata, embedding"
                         " FROM az_vector_records ORDER BY collection_id, seq")):
                    out.write(f"COPY {table} ({cols}) FROM stdin;\n".encode("utf-8"))
                    with conn.cursor() as cur:
                        with cur.copy(f"COPY ({select}) TO STDOUT") as copy:
                            for block in copy:
                                out.write(block)
                    out.write(b"\\.\n")
        out.write(b"COMMIT;\n")
        return {k: int(v) for k, v in counts.items()}


def _close_quietly(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass
