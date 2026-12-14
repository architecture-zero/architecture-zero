"""Embed an export's documents and write them into the Postgres vector store,
then prove the store holds what the export held: the second half of moving
a store (az_core 1.8.0, 2026-12-01; az_core.vector_export is the first).

    python -m az_core.vector_import --in /export/vectors.jsonl \\
        --embed-base https://<the embedding server> --embed-model nomic-embed-text \\
        [--prefix-mode none|nomic] [--dry-run | --verify-only]

Runs in the new backend image, where az_core, psycopg and numpy are; it
needs no chromadb. The store is VECTOR_DATABASE_URL (or --database-url), its
password VECTOR_DB_PASSWORD, as the backend reads them; the embedder is the
one the operator names here, not the backend's EMBED_BASE, so a store can be
embedded on a GPU node while the backend queries on its own CPU.

WHAT A RUN DOES, in order, and where it stops:

1. Reads the whole export and checks it before anything else: its format,
   every record under its collection, the end line's counts (a file cut
   short has none), ids unique, every record one the store would take (the
   store's own refusals, az_core.vector_store.check_records), every record
   with text to embed. A metadata that is an empty mapping is written as
   none (chromadb answered either). Refused: exit 2, nothing written.
2. Stamps the embedder (az_core.embedder_stamp): its version from
   /api/version, the probe embedded through /api/embed.
3. Plans each collection against the store: a row already there with the
   same text and metadata is kept (the resume point: a run that stopped part
   way is run again with the same command, and only what is missing is
   embedded); a row there with other text or metadata is replaced whole; a
   row there whose id the export does not hold, a collection with rows and
   no stamp, or a stamp that names another embedder, refuses the run (exit
   2, nothing written): the store is then not one made from this export by
   this embedder.
4. Embeds and writes, a batch at a time: one /api/embed call per batch with
   retries and a growing pause, then one upsert. ids, text and metadata
   verbatim. Each collection is stamped before its first row. A failure part
   way exits 1 with what was written; the next run resumes there.
5. Verifies, and exits 1 on any difference: per collection, the record
   count, the count per metadata `source`, per raw `trust` value and per
   trust tier (the tier the backend derives from `trust`, `auto_generated`
   and `from_file`: trust_tier below); every vector's width is the stamp's;
   and a sample of ids round-trips - the stored text and metadata are the
   export's, the stored vector is its own text's embedding now (cosine at
   least --min-cosine), and a search with it finds it.

--dry-run embeds nothing and writes nothing (not even the store's tables):
it checks the export, asks the server's version, reads the store, and says
per collection what a run would keep, embed and replace, and whether it
would refuse. --verify-only runs step 5 alone.

WHAT IT PRINTS: collection names, counts and embedder labels; a source name
only where its counts differ. Never a document's text, a metadata value
other than a source or trust word, a vector, a password or a header value.

THE EMBED BASE URL is the operator's own, and still checked: http or https,
a host, no user name or password in it (a credential in a URL lands in
shell history and process lists; --header-env reads a header's value from
the environment instead), no query or fragment. Requests never follow a
redirect and never go through a proxy from the environment, so the
documents go to the host named and nowhere else; a header from the
environment is sent only over https or to a loopback address.
"""

import argparse
import ipaddress
import json
import math
import os
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from az_core import __version__, embedder_stamp
from az_core.vector_export import FORMAT, FORMAT_VERSION

EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2

# The trust tiers the backends derive (backend/app/rag_config.py,
# derive_trust); a backend test holds trust_tier to that function.
TRUST_TIERS = ("system", "curated", "external", "untrusted")

_MAX_RESPONSE_BYTES = 256 * 1024 * 1024
# Every request names its client. Python's own User-Agent ("Python-urllib/3.x")
# is refused by Cloudflare's bot rules (403, error 1010) in front of the GPU
# node, so each import had to pass --header-env User-Agent:... (found at
# Northwind's cutover, 2026-12-12). A --header-env User-Agent still wins.
USER_AGENT = f"az-core-vector-import/{__version__}"


class Refused(Exception):
    """Nothing was written: the input, a setting or the store is not one this
    tool goes ahead with. The message names no document."""


class Failed(Exception):
    """The run stopped part way, or verification found a difference."""


def trust_tier(meta) -> str:
    """The tier a backend reads a chunk at: an explicit `trust` wins; an
    auto_generated chunk is system, a from_file one curated; anything else
    fails closed to untrusted."""
    m = meta or {}
    t = m.get("trust")
    if t in TRUST_TIERS:
        return t
    if m.get("auto_generated") == "true":
        return "system"
    if m.get("from_file") == "true":
        return "curated"
    return "untrusted"


# -- the export file -----------------------------------------------------------


class Export:
    """An export, read whole and checked: `order` the collection names as
    the file has them; `collections[name]` its metadata, its count and its
    records, each (id, document, metadata)."""

    def __init__(self):
        self.header = None
        self.order = []
        self.collections = {}
        self.empty_metadata = 0


def read_export(path: str, err=sys.stderr) -> Export:
    from az_core.vector_store import check_collection_name, check_records

    try:
        st = os.stat(path)
    except OSError:
        raise Refused("--in names no file that can be read")
    if os.name == "posix" and stat.S_IMODE(st.st_mode) & 0o077:
        print("note: the export can be read by others than its owner; it holds every "
              "document's text", file=err)
    exp = Export()
    current = None
    end = None
    with open(path, "r", encoding="utf-8") as f:
        for n, raw in enumerate(f, start=1):
            if end is not None:
                raise Refused(f"line {n}: a line after the end line")
            try:
                obj = json.loads(raw)
            except ValueError:
                raise Refused(f"line {n} is not JSON") from None
            kind = obj.get("type") if isinstance(obj, dict) else None
            if n == 1:
                if (kind != "header" or obj.get("format") != FORMAT
                        or obj.get("version") != FORMAT_VERSION):
                    raise Refused(f"line 1 is not a {FORMAT} version {FORMAT_VERSION} header")
                exp.header = obj
                continue
            if kind == "collection":
                name = obj.get("name")
                try:
                    check_collection_name(name)
                except ValueError:
                    raise Refused(f"line {n}: a collection name the store does not take") from None
                if name in exp.collections:
                    raise Refused(f"line {n}: collection {name} appears twice")
                count = obj.get("count")
                if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                    raise Refused(f"line {n}: collection {name} has no count")
                meta = obj.get("metadata")
                if meta is not None and not isinstance(meta, dict):
                    raise Refused(f"line {n}: collection {name}'s metadata is not a mapping")
                current = {"metadata": meta, "count": count, "records": [], "ids": set()}
                exp.collections[name] = current
                exp.order.append(name)
            elif kind == "record":
                name = obj.get("collection")
                if current is None or name != exp.order[-1]:
                    raise Refused(f"line {n}: a record outside its collection's block")
                rid, doc, meta = obj.get("id"), obj.get("document"), obj.get("metadata")
                if not isinstance(doc, str):
                    raise Refused(f"line {n}: a record with no text to embed (collection {name})")
                if meta == {}:
                    meta = None
                    exp.empty_metadata += 1
                try:
                    check_records([rid], [meta], [doc])
                except ValueError as e:
                    raise Refused(f"line {n}: a record the store would refuse "
                                  f"(collection {name}): {e}") from None
                if rid in current["ids"]:
                    raise Refused(f"line {n}: an id repeated in collection {name}")
                current["ids"].add(rid)
                current["records"].append((rid, doc, meta))
            elif kind == "end":
                end = obj
            else:
                raise Refused(f"line {n}: not a header, collection, record or end line")
    if exp.header is None:
        raise Refused("the export is empty")
    if end is None:
        raise Refused("the export has no end line: it was cut short")
    for name in exp.order:
        c = exp.collections[name]
        if len(c["records"]) != c["count"]:
            raise Refused(f"collection {name}: {len(c['records'])} records, its line counts "
                          f"{c['count']}")
        del c["ids"]
    want = {name: exp.collections[name]["count"] for name in exp.order}
    if end.get("collections") != want or end.get("records") != sum(want.values()):
        raise Refused("the end line's counts are not the file's")
    return exp


# -- the embedding server ------------------------------------------------------


def check_base_url(url: str) -> str:
    """The embed base URL, checked: http or https, a host, no credentials,
    no query or fragment, no whitespace. Returned without a trailing /."""
    if not isinstance(url, str) or not url or any(c.isspace() or ord(c) < 32 for c in url):
        raise Refused("--embed-base is a URL with no spaces or control characters")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise Refused("--embed-base is an http or https URL")
    if not parts.hostname:
        raise Refused("--embed-base names a host")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise Refused("--embed-base carries no user name or password; a credential goes in "
                      "a header read from the environment (--header-env)")
    if parts.query or parts.fragment:
        raise Refused("--embed-base has no query or fragment")
    try:
        parts.port
    except ValueError:
        raise Refused("--embed-base has a port that is not a number") from None
    return url.rstrip("/")


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def headers_from_env(specs, env) -> dict:
    """{header: value} from NAME:ENVVAR specs, each value read from the
    environment (never the command line). A spec, or a variable that is
    unset, refuses; a value is never shown."""
    out = {}
    for spec in specs or []:
        name, sep, var = spec.partition(":")
        name, var = name.strip(), var.strip()
        if not sep or not name or not var or any(c.isspace() for c in name):
            raise Refused("--header-env is HEADER-NAME:ENV_VAR")
        value = env.get(var)
        if not value:
            raise Refused(f"--header-env: the environment has no {var}")
        if any(c in value for c in "\r\n\x00"):
            raise Refused(f"--header-env: {var} holds a line break")
        out[name] = value
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _Retryable(Exception):
    pass


class Embedder:
    """The embedding server the operator named, spoken to as Ollama: GET
    /api/version, POST /api/embed {"model", "input": [texts]}."""

    def __init__(self, base: str, model: str, *, timeout: float = 120.0, retries: int = 5,
                 headers=None, sleep=time.sleep, backoff: float = 2.0):
        self.base = check_base_url(base)
        self.model = embedder_stamp.normalize_model(model)
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.headers = dict(headers or {})
        self.sleep = sleep
        self.backoff = backoff
        host = urllib.parse.urlsplit(self.base).hostname or ""
        if self.headers and not (self.base.startswith("https://") or _loopback(host)):
            raise Refused("--header-env headers are sent over https only (or to a loopback "
                          "address)")
        # No proxy from the environment, no redirects: the documents go to
        # the host named, and nowhere else.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
        self.calls = 0

    def where(self) -> str:
        p = urllib.parse.urlsplit(self.base)
        return f"{p.scheme}://{p.hostname}" + (f":{p.port}" if p.port else "")

    def _request(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        for k, v in self.headers.items():
            req.add_header(k, v)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                raise _Retryable(f"HTTP {e.code}") from None
            raise Failed(f"the embedding server answered HTTP {e.code} to {path}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            raise _Retryable(type(e).__name__) from None
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise Failed(f"the embedding server's answer to {path} is too large")
        try:
            return json.loads(raw)
        except ValueError:
            raise Failed(f"the embedding server's answer to {path} is not JSON") from None

    def version(self):
        """The server's reported version, or None when it reports none."""
        try:
            got = self._request("GET", "/api/version")
        except (_Retryable, Failed):
            return None
        v = got.get("version") if isinstance(got, dict) else None
        if not isinstance(v, str):
            return None
        return v.strip()[:64] or None

    def embed(self, texts: list) -> list:
        """One vector per text, in order, retried with a growing pause on a
        dropped connection, a timeout, a 429 or a 5xx."""
        attempt = 0
        while True:
            try:
                self.calls += 1
                got = self._request("POST", "/api/embed", {"model": self.model, "input": texts})
                break
            except _Retryable as e:
                if attempt >= self.retries:
                    raise Failed(f"the embedding server failed {attempt + 1} times ({e})") from None
                self.sleep(min(60.0, self.backoff * (2 ** attempt)))
                attempt += 1
        vectors = got.get("embeddings") if isinstance(got, dict) else None
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise Failed("the embedding server answered another number of vectors than "
                         "it was sent texts")
        width = None
        for v in vectors:
            if not isinstance(v, list) or not v or not all(
                    isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
                    for x in v):
                raise Failed("the embedding server answered a vector that is not a list of "
                             "finite numbers")
            if width is None:
                width = len(v)
            elif len(v) != width:
                raise Failed("the embedding server answered vectors of different widths")
        return vectors

    def stamp(self, prefix_mode: str) -> dict:
        probe = self.embed([embedder_stamp.PROBE_TEXT])[0]
        return embedder_stamp.make(self.model, self.version(), prefix_mode, probe)


# -- tallies -------------------------------------------------------------------


def tally(metas) -> dict:
    """What verification compares: the record count, and the count per
    `source`, per raw `trust` value and per trust tier."""
    out = {"records": 0, "source": {}, "trust": {}, "tier": {}}
    for m in metas:
        m = m or {}
        out["records"] += 1
        for key, value in (("source", m.get("source")), ("trust", m.get("trust")),
                           ("tier", trust_tier(m))):
            # Bounded: a source or trust value is a caller's text, printed
            # only where its counts differ.
            label = "(none)" if value is None else str(value)[:80]
            out[key][label] = out[key].get(label, 0) + 1
    return out


def _tally_differences(name: str, want: dict, got: dict) -> list:
    out = []
    if want["records"] != got["records"]:
        out.append(f"{name}: {got['records']} records, the export {want['records']}")
    for key in ("tier", "trust", "source"):
        if want[key] != got[key]:
            shown = sorted(k for k in set(want[key]) | set(got[key])
                           if want[key].get(k, 0) != got[key].get(k, 0))
            for k in shown[:20]:
                out.append(f"{name}: {key} {k}: {got[key].get(k, 0)} stored, the export "
                           f"{want[key].get(k, 0)}")
            if len(shown) > 20:
                out.append(f"{name}: {key}: {len(shown) - 20} more differ")
    return out


# -- the store -------------------------------------------------------------------


def _stored_rows(col, page: int = 1000) -> dict:
    """id -> (text, metadata) of every row the collection holds."""
    rows = {}
    offset = 0
    while True:
        got = col.get(include=["documents", "metadatas"], limit=page, offset=offset)
        for rid, doc, meta in zip(got["ids"], got["documents"], got["metadatas"]):
            rows[rid] = (doc, meta or None)
        if len(got["ids"]) < page:
            return rows
        offset += page


def _existing(client) -> dict:
    """{name: collection} the store holds now; {} for a store with no tables
    yet (a dry run never makes them)."""
    try:
        return {c.name: c for c in client.list_collections()}
    except Exception as e:
        if type(e).__name__ == "UndefinedTable":
            return {}
        raise


class Plan:
    def __init__(self, name):
        self.name = name
        self.exists = False
        self.stored_stamp = None
        self.keep = 0
        self.write = []          # (id, text, metadata) to embed and write
        self.replace = set()     # ids among them a row holds with other content
        self.extra = 0
        self.refusal = None


def plan(exp: Export, client, names, live=None, model=None, prefix_mode=None,
         version=None, min_cosine=embedder_stamp.DEFAULT_MIN_COSINE) -> list:
    """What a run would do per collection. `live` is the embedder's stamp;
    without it (a dry run, which embeds no probe) a stored stamp is held to
    the model, server version and mode alone."""
    found = _existing(client)
    plans = []
    for name in names:
        p = Plan(name)
        records = exp.collections[name]["records"]
        col = found.get(name)
        stored = {}
        if col is not None:
            p.exists = True
            p.stored_stamp = col.embedder if isinstance(col.embedder, dict) else None
            stored = _stored_rows(col)
        wanted = {rid for rid, _, _ in records}
        p.extra = sum(1 for rid in stored if rid not in wanted)
        for rid, doc, meta in records:
            if rid in stored:
                if stored[rid] == (doc, meta):
                    p.keep += 1
                    continue
                p.replace.add(rid)
            p.write.append((rid, doc, meta))
        if p.extra:
            p.refusal = (f"holds {p.extra} ids the export does not: it is not a store made "
                         "from this export (import into an empty store, before the backend "
                         "first starts on it)")
        elif stored and p.stored_stamp is None:
            p.refusal = "holds rows and no embedder stamp: they were not written by this tool"
        elif p.stored_stamp is not None:
            if live is not None:
                problems = embedder_stamp.differences(p.stored_stamp, live, min_cosine)
            else:
                problems = [f"{k} {p.stored_stamp.get(k) or 'unknown'} != {v or 'unknown'}"
                            for k, v in (("model", model), ("server_version", version),
                                         ("prefix_mode", prefix_mode))
                            if p.stored_stamp.get(k) != v]
            if problems:
                p.refusal = (f"is stamped by {embedder_stamp.label(p.stored_stamp)}, not this "
                             f"embedder ({'; '.join(problems)})")
        plans.append(p)
    return plans


def _collection_metadata(meta):
    """The collection metadata to create with: chromadb's index settings
    (hnsw:*) describe an index the new store does not have, and go."""
    if not meta:
        return None
    kept = {k: v for k, v in meta.items() if not str(k).startswith("hnsw:")}
    return kept or None


def import_collection(exp: Export, p: Plan, client, embedder: Embedder, live: dict,
                      prefix_mode: str, batch_size: int, out,
                      min_cosine: float = embedder_stamp.DEFAULT_MIN_COSINE) -> int:
    from az_core.vector_store import EmbedderMismatchError

    col = client.get_or_create_collection(
        p.name, metadata=_collection_metadata(exp.collections[p.name]["metadata"]))
    # Stamped before its first row; a stamp that is there already is this
    # embedder's (the plan checked it) unless another writer stamped it since.
    stamp = col.set_embedder(live)
    if embedder_stamp.differences(stamp, live, min_cosine):
        raise EmbedderMismatchError(f"collection {p.name} was stamped by another embedder "
                                    "while this run planned")
    written = 0
    last_said = time.monotonic()
    total = len(p.write)
    for start in range(0, total, batch_size):
        batch = p.write[start:start + batch_size]
        vectors = embedder.embed([embedder_stamp.prefixed(doc, prefix_mode, "document")
                                  for _, doc, _ in batch])
        if len(vectors[0]) != live["dimension"]:
            raise Failed(f"collection {p.name}: the embedder answered vectors {len(vectors[0])} "
                         f"wide, its probe {live['dimension']}")
        ids = [rid for rid, _, _ in batch]
        stale = [rid for rid in ids if rid in p.replace]
        if stale:
            # Replaced whole: the store merges metadata on an upsert, and a
            # key the stored row holds and the export does not must go.
            col.delete(ids=stale)
        col.upsert(ids=ids, embeddings=vectors, documents=[d for _, d, _ in batch],
                   metadatas=[m for _, _, m in batch])
        written += len(batch)
        if time.monotonic() - last_said >= 10 or written == total:
            print(f"  {p.name}: {written}/{total} embedded and written", file=out)
            last_said = time.monotonic()
    return written


def _sample(records, n: int) -> list:
    """Up to n records spread evenly through the collection, first and last
    included: the same ones every run."""
    if n <= 0 or not records:
        return []
    if len(records) <= n:
        return list(records)
    step = (len(records) - 1) / (n - 1) if n > 1 else 0
    picks = sorted({round(i * step) for i in range(n)})
    return [records[i] for i in picks]


def verify(exp: Export, client, names, embedder, live, prefix_mode, sample: int,
           min_cosine: float) -> list:
    """Every difference between the store and the export, as a line; []
    when the store holds what the export held."""
    import numpy as np

    problems = []
    found = _existing(client)
    widths = {name: s.get("dimension") for name, s in client.summary().items()}
    for name in names:
        records = exp.collections[name]["records"]
        col = found.get(name)
        if col is None:
            problems.append(f"{name}: not in the store")
            continue
        stamp = col.embedder if isinstance(col.embedder, dict) else None
        if stamp is None:
            problems.append(f"{name}: no embedder stamp")
        else:
            diff = embedder_stamp.differences(stamp, live, min_cosine)
            if diff:
                problems.append(f"{name}: stamped by {embedder_stamp.label(stamp)}, not "
                                f"{embedder_stamp.label(live)} ({'; '.join(diff)})")
        rows = _stored_rows(col)
        problems += _tally_differences(name, tally(m for _, _, m in records),
                                       tally(m for _, m in rows.values()))
        width = widths.get(name)
        if records and width != live["dimension"]:
            problems.append(f"{name}: vectors {width} wide, the embedder's {live['dimension']}")
        picked = _sample(records, sample)
        if not picked:
            continue
        got = col.get(ids=[rid for rid, _, _ in picked],
                      include=["documents", "metadatas", "embeddings"])
        stored = {rid: (doc, meta or None, vec) for rid, doc, meta, vec in
                  zip(got["ids"], got["documents"], got["metadatas"], got["embeddings"])}
        fresh = embedder.embed([embedder_stamp.prefixed(doc, prefix_mode, "document")
                                for _, doc, _ in picked])
        bad = {"missing": 0, "text": 0, "metadata": 0, "vector": 0, "search": 0}
        for (rid, doc, meta), now in zip(picked, fresh):
            if rid not in stored:
                bad["missing"] += 1
                continue
            sdoc, smeta, svec = stored[rid]
            if sdoc != doc:
                bad["text"] += 1
            if smeta != meta:
                bad["metadata"] += 1
            a, b = np.asarray(svec, dtype=np.float64), np.asarray(now, dtype=np.float64)
            denom = float(np.linalg.norm(a) * np.linalg.norm(b))
            if a.shape != b.shape or denom == 0.0 or float(a @ b) / denom < min_cosine:
                bad["vector"] += 1
                continue
            hit = col.query(query_embeddings=[a.tolist()], n_results=1,
                            include=["distances"])
            if not hit["distances"][0] or hit["distances"][0][0] > 1e-5:
                bad["search"] += 1
        for what, n in bad.items():
            if n:
                problems.append(f"{name}: {n} of {len(picked)} sampled ids: "
                                + {"missing": "not in the store",
                                   "text": "stored text is not the export's",
                                   "metadata": "stored metadata is not the export's",
                                   "vector": "stored vector is not its text's embedding",
                                   "search": "a search with its own vector does not find it"}[what])
    return problems


# -- the command -----------------------------------------------------------------


def _parser():
    p = argparse.ArgumentParser(
        prog="python -m az_core.vector_import",
        description="Embed an az-vector-export file's documents into the Postgres vector "
                    "store, stamp each collection with the embedder, and verify.")
    p.add_argument("--in", dest="path", required=True, help="the export file (JSONL)")
    p.add_argument("--embed-base", required=True,
                   help="the embedding server's base URL (Ollama's API), e.g. http://host:11434")
    p.add_argument("--embed-model", required=True, help="the embedding model, e.g. nomic-embed-text")
    p.add_argument("--prefix-mode", default="none", choices=embedder_stamp.PREFIX_MODES,
                   help="none (default), or nomic: search_document: / search_query: prefixes")
    p.add_argument("--database-url", default=None,
                   help="the store (default: VECTOR_DATABASE_URL); its password is "
                        "VECTOR_DB_PASSWORD")
    p.add_argument("--collection", action="append", default=[],
                   help="only this collection of the export (repeatable)")
    p.add_argument("--batch-size", type=int, default=32)
    p.add_argument("--retries", type=int, default=5)
    p.add_argument("--timeout", type=float, default=120.0, help="seconds per embed request")
    p.add_argument("--sample", type=int, default=50, help="ids per collection to round-trip")
    p.add_argument("--min-cosine", type=float, default=embedder_stamp.DEFAULT_MIN_COSINE)
    p.add_argument("--header-env", action="append", default=[],
                   help="HEADER-NAME:ENV_VAR, a header for the embedding server whose value "
                        "is read from the environment (repeatable)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="embed nothing, write nothing: say what a run would do")
    mode.add_argument("--verify-only", action="store_true",
                      help="write nothing: verify the store against the export")
    return p


def main(argv=None, *, env=None, out=None, err=None, sleep=time.sleep) -> int:
    env = os.environ if env is None else env
    out = out or sys.stdout
    err = err or sys.stderr
    args = _parser().parse_args(argv)
    if args.batch_size < 1 or args.batch_size > 1024:
        print("refused: --batch-size is 1 to 1024", file=err)
        return EXIT_REFUSED
    if not 0.0 < args.min_cosine <= 1.0:
        print("refused: --min-cosine is above 0 and at most 1", file=err)
        return EXIT_REFUSED
    try:
        exp = read_export(args.path, err)
        names = list(exp.order)
        if args.collection:
            missing = sorted(set(args.collection) - set(names))
            if missing:
                raise Refused("the export holds no collection named " + ", ".join(missing))
            names = [n for n in names if n in set(args.collection)]
        embedder = Embedder(args.embed_base, args.embed_model, timeout=args.timeout,
                            retries=args.retries,
                            headers=headers_from_env(args.header_env, env), sleep=sleep)
        dsn = args.database_url or env.get("VECTOR_DATABASE_URL")
        if not dsn:
            raise Refused("no store: --database-url or VECTOR_DATABASE_URL")
    except Refused as e:
        print(f"refused: {e}", file=err)
        return EXIT_REFUSED

    from az_core.vector_store import PgVectorClient, VectorStoreError

    client = PgVectorClient(dsn, password=env.get("VECTOR_DB_PASSWORD") or None, pool_size=2,
                            application_name="az-vector-import",
                            create_schema=not args.dry_run)
    total = sum(exp.collections[n]["count"] for n in names)
    print(f"export: {total} records in {len(names)} collections"
          + (f" ({exp.empty_metadata} empty metadata written as none)"
             if exp.empty_metadata else ""), file=out)
    print(f"store: {client.describe()}", file=out)
    try:
        if args.dry_run:
            version = embedder.version()
            label = f"{embedder.model}@{version or 'unknown'}/{args.prefix_mode}"
            print(f"embedder: {label} at {embedder.where()} (dry run: nothing embedded)", file=out)
            plans = plan(exp, client, names, model=embedder.model, prefix_mode=args.prefix_mode,
                         version=version)
            refused = _say_plans(plans, args.batch_size, out)
            print("dry run: nothing was embedded or written", file=out)
            return EXIT_REFUSED if refused else EXIT_OK
        live = embedder.stamp(args.prefix_mode)
        print(f"embedder: {embedder_stamp.label(live)} at {embedder.where()}, "
              f"{live['dimension']} wide", file=out)
        if not args.verify_only:
            plans = plan(exp, client, names, live=live, min_cosine=args.min_cosine)
            if _say_plans(plans, args.batch_size, out):
                print("refused: nothing was written", file=err)
                return EXIT_REFUSED
            for p in plans:
                try:
                    import_collection(exp, p, client, embedder, live, args.prefix_mode,
                                      args.batch_size, out, args.min_cosine)
                except (Failed, VectorStoreError, ValueError) as e:
                    print(f"failed in {p.name}: {e}. What was written stays; run the same "
                          "command again to resume from it.", file=err)
                    return EXIT_FAILED
        problems = verify(exp, client, names, embedder, live, args.prefix_mode, args.sample,
                          args.min_cosine)
    except KeyboardInterrupt:
        print("stopped: what was written stays; run the same command again to resume",
              file=err)
        return EXIT_FAILED
    except Failed as e:
        print(f"failed: {e}", file=err)
        return EXIT_FAILED
    except VectorStoreError as e:
        print(f"failed: {e}", file=err)
        return EXIT_FAILED
    except Exception as e:
        # By its type alone: a driver's message can quote a value it was sent.
        print(f"failed: {type(e).__name__}. What was written stays; run the same "
              "command again to resume from it.", file=err)
        return EXIT_FAILED
    finally:
        client.close()
    if problems:
        print(f"verify: {len(problems)} differences between the store and the export:", file=err)
        for line in problems:
            print(f"  {line}", file=err)
        return EXIT_FAILED
    for n in names:
        print(f"verify: {n}: {exp.collections[n]['count']} records, sources, trust and tiers "
              "match; sample round-trips", file=out)
    print(f"verify: the store holds the export ({total} records)", file=out)
    return EXIT_OK


def _say_plans(plans, batch_size: int, out) -> bool:
    refused = False
    for p in plans:
        stamp = "unstamped" if p.stored_stamp is None else embedder_stamp.label(p.stored_stamp)
        state = "new" if not p.exists else f"exists, {stamp}"
        line = (f"plan: {p.name} ({state}): keep {p.keep}, embed {len(p.write)} "
                f"({len(p.replace)} replacing other content) in "
                f"{math.ceil(len(p.write) / batch_size) if p.write else 0} batches")
        if p.refusal:
            refused = True
            line += f"; REFUSED: {p.name} {p.refusal}"
        print(line, file=out)
    return refused


if __name__ == "__main__":
    sys.exit(main())
