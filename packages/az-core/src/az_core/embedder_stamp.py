"""The embedder stamp: which embedder made a collection's vectors.

WHY (2026-12-01). A vector only means something next to the vectors made by
the same embedder: the same model, served by the same engine, fed the same
way. Nothing recorded which embedder made the stored ones. Chunk ids are
content-addressed, so an unchanged chunk is never embedded again, and a
change of embedder was silent: Ollama 0.30.0 began lowercasing
nomic-embed-text's input (every mixed-case vector moved, the worst probe to a
cosine of 0.737), and a store made before it answered queries embedded after
it with nothing failing, only retrieval quietly worse. The stamp makes that
change a refusal with a reason.

WHAT A STAMP HOLDS (a JSON object, one per collection):

  format          1
  model           the model asked for, as the server names it
                  ("nomic-embed-text"; a ":latest" tag is the same model and
                  is dropped)
  server_version  what the embedding server reports itself to be (Ollama's
                  /api/version), or null for a server that reports nothing
  prefix_mode     "none", or "nomic": nomic-embed-text's task prefixes, a
                  document embedded as "search_document: <text>" and a
                  query as "search_query: <text>"
  dimension       the vectors' width
  probe_sha256    the probe's vector, scaled to unit length and rounded to
                  4 decimals, hashed
  probe           the same unit vector rounded to 6 decimals
  stamped_at      when, in UTC

THE PROBE is PROBE_TEXT, a fixed public sentence, embedded with no prefix:
the same text on every surface, so two stamps can be compared anywhere. It is
mixed case and carries digits and punctuation on purpose: the 0.30.0 change
moved only text that was not already lowercase. It holds nothing of anyone's
documents, so the probe vector is no secret and is kept whole in the stamp.

COMPARING two stamps (differences): model, server_version, prefix_mode and
dimension must be equal. The probe matches when the two hashes are equal, or
else when the two probe vectors' cosine reaches min_cosine (default 0.9999).
Not the hash alone, because the plan this was built for embeds every document
once on a GPU node and every query on the serving machine's CPU, and the same
model and version on the two agree to about five nines, not bit for bit (the
2026-08-24 seam read put the worst case at 0.9999954); the lowercasing change
was three orders of magnitude past that. Each difference is a short phrase
naming the field and both values; never a vector.

THE LABEL (label) is "<model>@<server_version>/<prefix_mode>": what a log line
names an embedder by, and what an operator writes to acknowledge one on
purpose (a backend's EMBED_STAMP_ACCEPT). An acknowledgment names the
embedder it accepts, so one left set after its migration accepts nothing
else.

Standard library only, and nothing from a host: this module is read by the
backend, the vector store and the migration tool (az_core.vector_import).
"""

import datetime
import hashlib
import json
import math

FORMAT = 1

PROBE_TEXT = ("Architecture Zero embedder probe, format 1: The Quick Brown Fox "
              "jumps over 13 LAZY dogs at 04:05 on Tuesday; MiXeD CaSe on purpose.")

PREFIX_MODES = ("none", "nomic")
_PREFIXES = {"nomic": {"document": "search_document: ", "query": "search_query: "}}

DEFAULT_MIN_COSINE = 0.9999

_HASH_DECIMALS = 4
_KEEP_DECIMALS = 6
_MAX_DIMENSION = 16000


def check_prefix_mode(mode) -> str:
    """`mode` when it is one this module knows; ValueError naming the ones it
    does otherwise."""
    if mode not in PREFIX_MODES:
        raise ValueError(f"a prefix mode is one of {', '.join(PREFIX_MODES)}")
    return mode


def prefixed(text: str, mode: str, kind: str) -> str:
    """`text` as the embedder is fed it in `mode`, for a "document" or a
    "query". In mode "none", the text unchanged."""
    check_prefix_mode(mode)
    if kind not in ("document", "query"):
        raise ValueError("kind is document or query")
    if mode == "none":
        return text
    return _PREFIXES[mode][kind] + text


def normalize_model(name) -> str:
    """The model name a stamp keeps: stripped, and a trailing ":latest"
    dropped (the server reads "nomic-embed-text" as "nomic-embed-text:latest")."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("an embedding model is named")
    name = name.strip()
    if name.endswith(":latest"):
        name = name[: -len(":latest")]
    return name


def _unit(vector) -> list:
    if hasattr(vector, "tolist"):
        vector = vector.tolist()
    if not isinstance(vector, (list, tuple)) or not vector:
        raise ValueError("a probe vector is a non-empty list of numbers")
    if len(vector) > _MAX_DIMENSION:
        raise ValueError(f"a probe vector is at most {_MAX_DIMENSION} wide")
    values = []
    for x in vector:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            raise ValueError("a probe vector holds numbers")
        x = float(x)
        if not math.isfinite(x):
            raise ValueError("a probe vector holds finite numbers")
        values.append(x)
    norm = math.sqrt(math.fsum(x * x for x in values))
    if norm == 0.0:
        return [0.0] * len(values)
    return [x / norm for x in values]


def _rounded(values, decimals: int) -> list:
    # + 0.0 turns a -0.0 into 0.0, so a sign on a zero cannot change a hash.
    return [round(x, decimals) + 0.0 for x in values]


def probe_sha256(vector) -> str:
    """The probe's fingerprint: its unit vector rounded to 4 decimals, as
    compact JSON, hashed. Scaled first, so a server that answers unit vectors
    (Ollama's /api/embed) and one that does not (its /api/embeddings) give
    one fingerprint for one model."""
    payload = json.dumps(_rounded(_unit(vector), _HASH_DECIMALS), separators=(",", ":"))
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def make(model, server_version, prefix_mode, probe_vector, now=None) -> dict:
    """A stamp for the embedder that answered `probe_vector` for PROBE_TEXT
    (embedded with no prefix)."""
    check_prefix_mode(prefix_mode)
    unit = _unit(probe_vector)
    if server_version is not None:
        if not isinstance(server_version, str):
            raise ValueError("a server version is a string or None")
        server_version = server_version.strip()[:64] or None
    when = now or datetime.datetime.now(datetime.timezone.utc)
    return {
        "format": FORMAT,
        "model": normalize_model(model),
        "server_version": server_version,
        "prefix_mode": prefix_mode,
        "dimension": len(unit),
        "probe_sha256": probe_sha256(unit),
        "probe": _rounded(unit, _KEEP_DECIMALS),
        "stamped_at": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def check(stamp) -> dict:
    """`stamp` when it has a stamp's shape; ValueError otherwise. For a stamp
    read back from storage or from a file, before anything compares it."""
    if not isinstance(stamp, dict):
        raise ValueError("an embedder stamp is a JSON object")
    if stamp.get("format") != FORMAT:
        raise ValueError(f"an embedder stamp of format {FORMAT} is expected")
    normalize_model(stamp.get("model"))
    check_prefix_mode(stamp.get("prefix_mode"))
    version = stamp.get("server_version")
    if version is not None and not isinstance(version, str):
        raise ValueError("an embedder stamp's server_version is a string or null")
    dimension = stamp.get("dimension")
    if isinstance(dimension, bool) or not isinstance(dimension, int) or not 1 <= dimension <= _MAX_DIMENSION:
        raise ValueError("an embedder stamp's dimension is a positive int")
    digest = stamp.get("probe_sha256")
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("an embedder stamp's probe_sha256 is a sha256 in hex")
    probe = stamp.get("probe")
    if not isinstance(probe, list) or len(probe) != dimension:
        raise ValueError("an embedder stamp's probe is a list of its dimension's width")
    _unit(probe)
    return stamp


def label(stamp) -> str:
    """"<model>@<server_version>/<prefix_mode>", "unknown" for a version the
    server did not report."""
    return "{}@{}/{}".format(stamp.get("model"), stamp.get("server_version") or "unknown",
                             stamp.get("prefix_mode"))


def probe_cosine(a, b) -> float:
    """The cosine of two stamps' probe vectors (0.0 when either is zero or
    their widths differ)."""
    pa, pb = a.get("probe") or [], b.get("probe") or []
    if len(pa) != len(pb) or not pa:
        return 0.0
    ua, ub = _unit(pa), _unit(pb)
    return math.fsum(x * y for x, y in zip(ua, ub))


def differences(stored, live, min_cosine: float = DEFAULT_MIN_COSINE) -> list:
    """What differs between the embedder that made the stored vectors and
    the one embedding now: a short phrase per field, naming both values and
    never a vector. [] when they are the same embedder."""
    out = []
    for key in ("model", "server_version", "prefix_mode", "dimension"):
        if stored.get(key) != live.get(key):
            out.append(f"{key} {_shown(stored.get(key))} != {_shown(live.get(key))}")
    if stored.get("probe_sha256") != live.get("probe_sha256"):
        cosine = probe_cosine(stored, live)
        if cosine < min_cosine:
            out.append(f"probe cosine {cosine:.6f} < {min_cosine}")
    return out


def _shown(value) -> str:
    return "unknown" if value is None else str(value)[:64]


def accepts(accept_label, live) -> bool:
    """Whether an operator's acknowledgment (a label) names the live
    embedder: an empty one accepts nothing."""
    return bool(accept_label) and accept_label.strip() == label(live)
