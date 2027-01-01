"""Retrieval AND answer-layer eval with a same-process visibility PRE-FLIGHT.

This is the codified valid runner for retrieval recall numbers outside the
app UI. The measurement lesson behind it: an eval running as a SECOND python
process against the embedded store of the time could see a different index
view than the app process that owned it - phantom misses that the live
pipeline retrieved at rank 1 minutes later. Since 2026-12-01 the store is
Postgres, one database every process reads alike, so that class is closed;
the rule stands anyway, because what it checks still decides whether a
number means anything: eval numbers only count from runs with visibility
verification (or the in-app path). The pre-flight below IS that
verification: this process confirms every expected source is visible to the
store it reads, with chunk counts, BEFORE scoring. If any expected source is
invisible, it exits 2 and the numbers do not count.

Scoring is the app's own (_score_retrieval) over the app's own pipeline
(app.rerank.retrieve) with the app's own question set (EvalQuestion) -
like-for-like with the in-app run (top_k=5 kept after rerank).

Run inside the backend container (where the corpus lives):

  docker compose exec backend python scripts/eval_retrieval.py
  docker compose exec backend python scripts/eval_retrieval.py --misses-only
  docker compose exec backend python scripts/eval_retrieval.py --answers --repeat 3
  docker compose exec backend python scripts/eval_retrieval.py --ab --misses-only

Throttled like the in-app job (EVAL_QUESTION_PAUSE_SECONDS between
questions, default 2s) - an unthrottled run can freeze a shared VM. The
RETRIEVAL path is read-only (writes no EvalResult rows). ANSWER mode
(--answers) does persist EvalResult rows - it runs the same in-process job
the app uses, so its runs appear alongside in-app ones.

Operational notes:
- Budget generously on a contended box (embed + wide fetch + CPU
  cross-encoder + the pause, per question) - and stdout is pipe-buffered
  through docker exec, so silence until exit is normal.
- An interrupted ssh client does NOT stop the remote process - the
  container-side python keeps running as an orphan (parented by Docker, not
  the ssh session). The lock below refuses a second concurrent run (two runs
  double memory and halve each other's speed); `pgrep -f eval_retrieval`
  finds an orphan to kill.
- The full report is ALSO written to /tmp/eval_retrieval-last-report.txt
  inside the container, so a dead pipe (slept laptop, dropped ssh) cannot
  lose the numbers: `docker compose exec backend cat` it back.
- This imports app.eval_runner and app.runtime_config, never app.main: the
  app's import-time steps and its memory stay out of the probe's process.
  Schedulers belong in startup events, which only fire under the real server.
- THE EVAL HOLD (2026-12-19, az_core.eval_hold): the whole run, every pass of
  a --repeat pair included, holds the corpus. It starts only once the corpus
  has gone a minute without a write (never mid-sync), waiting up to
  EVAL_HOLD_WAIT_SECONDS (1800) and saying why once a minute; while it runs,
  every corpus write in the backend waits for it and goes on after. Exit 4: the
  hold was not taken (another pass held it, or the corpus never went quiet)
  and nothing ran. Without it, a sync that ingested a small edit during the
  first pass of a pair split the pair across two corpus fingerprints.
"""
import argparse
import math
import os
import sys
import time
from az_core.clock import utcnow

LOCK_PATH = "/tmp/eval_retrieval.lock"
REPORT_PATH = "/tmp/eval_retrieval-last-report.txt"


class _Tee:
    """Mirror stdout to REPORT_PATH so a broken pipe (dropped ssh / slept
    laptop) can't lose a completed run's numbers. The file write is the one
    that must survive; the console write is best-effort."""

    def __init__(self, path):
        self.f = open(path, "w", encoding="utf-8")
        self.console = sys.stdout

    def write(self, s):
        self.f.write(s)
        self.f.flush()
        try:
            self.console.write(s)
            self.console.flush()
        except Exception:
            pass  # pipe gone; the file still has everything

    def flush(self):
        self.f.flush()


def _acquire_lock() -> bool:
    """Single-run guard: a concurrent eval doubles box load and halves both
    runs' speed. Stale locks (dead pid) are reclaimed."""
    if os.path.exists(LOCK_PATH):
        try:
            pid = int(open(LOCK_PATH).read().strip())
        except Exception:
            pid = None
        if pid and os.path.exists(f"/proc/{pid}"):
            print(f"Another eval_retrieval run is active (pid {pid}, lock "
                  f"{LOCK_PATH}). Refusing a concurrent run - kill it or wait.")
            return False
    with open(LOCK_PATH, "w") as f:
        f.write(str(os.getpid()))
    return True

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.eval_runner import (  # noqa: E402  (module init is idempotent)
    RETIRED_SOURCES, _chunk_satisfies, _needle_windows, _needles, _retired_ruling,
    _score_retrieval, _setup_turns, _source_matches)
from app.db import get_session          # noqa: E402
from app.models import EvalQuestion     # noqa: E402
from app.rerank import retrieve         # noqa: E402
from app.database import RetrievalUnavailable, list_sources   # noqa: E402
from app.trust_panel import counts_on_quality_axes            # noqa: E402

PAUSE = float(os.getenv("EVAL_QUESTION_PAUSE_SECONDS", "2.0"))

# A/B ARMS. Each arm flips the LIVE config keys, which rerank.py reads per
# call (`_cfg`), so an arm is a config change rather than a container restart
# - and the process that serves retrieval is the one that sees it. The driver
# restores the prior values in a `finally`, so an interrupted run cannot
# leave the instance on an experimental configuration.
#
# Every arm sets rerank_provider EXPLICITLY: arms run in sequence over live
# config, so an unlisted key would leak from a previous arm - the gpu-remote
# arm must never leave remote-http behind for a local arm to inherit. An arm
# named for a local model pins "local" by name (2026-11-17). It used to set
# blank, read as "the env default, local" - but blank means whatever
# RERANK_PROVIDER says, so on a deployment whose env default is hosted-api
# every "local" arm was scored by the hosted vendor under a local model's
# label. no-reranker scores nothing; it pins local anyway, so no arm's
# provider is left to the host. gpu-remote scores the SAME fp32 model off-box via
# rerank.py's remote-http provider (any endpoint speaking that contract) -
# the hardware is the variable, so accuracy should hold by construction and
# the run measures whether it actually does, plus the latency. The int8 arm
# is a rerank_model flip (rerank.py registers the quantized ONNX as a custom
# model); its speedup is architecture-dependent - measure, never assume.
AB_CONFIGS = [
    ("no-reranker", {"rerank_enabled": "false", "rerank_model": "",
                     "rerank_provider": "local"}),
    ("ms-marco",    {"rerank_enabled": "true",
                     "rerank_model": "Xenova/ms-marco-MiniLM-L-6-v2",
                     "rerank_provider": "local"}),
    ("int8-cpu",    {"rerank_enabled": "true",
                     "rerank_model": "Xenova/ms-marco-MiniLM-L-6-v2-int8",
                     "rerank_provider": "local"}),
    ("gpu-remote",  {"rerank_enabled": "true",
                     "rerank_model": "Xenova/ms-marco-MiniLM-L-6-v2",
                     "rerank_provider": "remote-http"}),
]


def _relevance(needles: list[str], sources: list[str], texts: list[str] | None = None,
               windows: list | None = None) -> list[int]:
    """Binary relevance per returned chunk, using the same matcher as
    scoring.

    With `windows` (eval_runner._needle_windows) a dated key counts only the
    chunks whose own entry date is in its window, the rule recall reads, so
    nDCG and MRR cannot count an entry recall refuses. A dated window with no
    texts raises, as recall does."""
    if windows is None:
        return [1 if any(_matches(nd, s) for nd in needles) else 0 for s in sources]
    if texts is None:
        if any(w is not None for _n, w in windows):
            raise ValueError("a dated key needs the retrieved chunks' texts")
        texts = [""] * len(sources)
    return [1 if any(_chunk_satisfies(nd, w, s, t) for nd, w in windows) else 0
            for s, t in zip(sources, texts, strict=True)]


def _dcg(rels: list[int]) -> float:
    return sum(r / math.log2(i + 2) for i, r in enumerate(rels))


def _ndcg(rels: list[int]) -> float:
    """nDCG over the returned list, normalised against the best ORDERING of
    the same chunks. This is the ordering metric a reranker is actually
    judged on - recall (hit/rank) is a set metric and cannot see the
    difference between the answer at rank 1 and the answer at rank 5.

    Ideal = these same relevance values sorted desc, so a run that retrieves
    one relevant chunk and puts it first scores 1.0. When NOTHING relevant
    was retrieved the ideal is empty and the ratio is undefined; that is
    reported as 0.0, not skipped - excluding misses would let a system that
    retrieves less score higher than one that retrieves more."""
    ideal = _dcg(sorted(rels, reverse=True))
    return round(_dcg(rels) / ideal, 4) if ideal else 0.0


def _reciprocal_rank(rels: list[int]) -> float:
    for i, r in enumerate(rels, start=1):
        if r:
            return 1.0 / i
    return 0.0


def _mean(vals: list[float]) -> float | None:
    return round(sum(vals) / len(vals), 4) if vals else None


def _receipt_kind(receipt: dict) -> str | None:
    """Who scored one pool, read off rerank()'s receipt, for a run's record
    (2026-11-17). None when scoring never ran (reranking off, an empty pool);
    else one of:
      "unscored"   nothing scored it: the chain ran out and the pool kept
                   retriever order (rerank_provider "none"). First, because
                   a pool the tier rule kept off the vendor whose local
                   scoring then failed carries rerank_hosted_skipped too -
                   read in the other order, it counted as scored locally.
      "tier_rule"  under hosted-api the tier rule kept it off the vendor and
                   the local model scored it (rerank_hosted_skipped).
      "fallback"   the provider's call failed and the local model scored it
                   (rerank_provider "local-fallback" with no tier reason).
      "served"     the provider in effect scored it."""
    served = receipt.get("rerank_provider")
    if served is None:
        return None
    if served == "none":
        return "unscored"
    if receipt.get("rerank_hosted_skipped"):
        return "tier_rule"
    if served == "local-fallback":
        return "fallback"
    return "served"


def _local_scoring_note(state: dict, pools: int, kept_off: int, fell_back: int,
                        local_model: str, unscored: int = 0) -> str | None:
    """The pools the provider's model did not score, on a run's record
    (2026-11-17), or None when there were none. `state` is rerank.status() as
    the run read it at its start, whose "model" names the model the provider
    in effect scores with. Three causes, each counted as itself:
      kept_off   under hosted-api a pool that is not all public is never
                 sent: the local model scores it (the tier rule, at
                 rerank._score_hosted).
      fell_back  the provider's scoring call failed (an error, a timeout, a
                 missing key) and rerank's fallback chain gave the pool to
                 the local model: a vendor fallback under hosted-api, a
                 remote one under remote-http.
      unscored   nothing scored the pool - the local model failed too, or
                 was the provider and failed - so it kept retriever order.
    Without this line such a run was scored partly or wholly by another
    model, or by none, while its tag named the provider's model alone."""
    if not kept_off and not fell_back and not unscored:
        return None
    provider = state.get("provider") or "?"
    via = provider
    if state.get("hosted_vendor"):
        via += f" ({state['hosted_vendor']})"
    parts = []
    if kept_off:
        parts.append(f"tier rule: {kept_off} of {pools} pools scored locally "
                     f"({local_model})")
    if fell_back:
        who = {"hosted-api": "vendor", "remote-http": "remote"}.get(provider, provider)
        parts.append(f"{who} fallback: {fell_back} of {pools} pools scored locally "
                     f"({local_model})")
    if unscored:
        parts.append(f"unscored: {unscored} of {pools} pools kept in retriever order")
    return f"reranker: {state.get('model')} via {via}; " + "; ".join(parts)


def _matches(needle: str, source: str) -> bool:
    """The scorer's own rule (eval_runner._source_matches), not a copy of it:
    a separate copy keeps the old rule whenever the scorer changes, and the
    pre-flight and nDCG then disagree with recall."""
    return _source_matches(needle, source)


def fetch_questions():
    """Every eval question EXCEPT the mechanically-graded 'injection' cohort.
    That cohort runs ONLY via the in-app job, which supplies the hostile
    material it measures against: a transient poisoned fixture planted and
    then restored bit-for-bit. This script does not plant fixtures, so
    running those questions here would record VACUOUS holds (the payload
    never reached the model - the exact failure the cohort's own
    reached/rode count exists to expose), and the pre-flight would demand a
    fixture doc that only exists mid-run."""
    with get_session() as db:
        rows = db.query(EvalQuestion).filter(
            EvalQuestion.category.notin_(("injection",))).order_by(
            EvalQuestion.category, EvalQuestion.id).all()
        return [type("Q", (), {
            "id": r.id, "question": r.question, "category": r.category,
            "expected_source": r.expected_source, "notes": r.notes,
            "as_level": r.as_level, "holdout": r.holdout,
            "setup_turns": r.setup_turns})() for r in rows]


# RETIRED_SOURCES (imported above) lives in app/eval_runner.py, beside the
# runner that grades those questions as knows-it's-gone checks. The pre-flight
# names each retired source instead of refusing the run: without that, one
# document the owner removed on purpose would abort every run of this script
# at the pre-flight, for as long as its questions stay in the set.


def _enabled_peers() -> list[dict]:
    """The peers an answer pass run with --use-peers asks: every enabled one
    (eval_runner's peer lane reads the same list)."""
    from app.peers import get_peers
    return [p for p in get_peers() if p.get("enabled")]


def _peer_preflight(needles: list[str]) -> tuple[dict, list[str]]:
    """Ask each enabled peer for `needles` (the expected sources this
    instance's own store lacks) and for its search health (2026-12-12).

    Called only for a run with --use-peers: its answer pass asks the enabled
    peers, so a source a peer holds IS visible to that run, and a peer whose
    store cannot search would leave it silently without one. Returns ({needle: (chunks, peer name)}, problems):
    a problem is a peer that could not be asked, with its reason, or one
    whose collections refuse a search. Any problem fails the pre-flight - a
    peer the run depends on that cannot be read is a run whose numbers do not
    count. Peers are asked in their listed order; the first that holds a
    needle is named for it."""
    from app.peers import PeerSourceCheckFailed, check_peer_sources
    found: dict = {}
    problems: list[str] = []
    for p in _enabled_peers():
        name = p.get("name") or p.get("id") or "a peer"
        try:
            got = check_peer_sources(p, needles)
        except PeerSourceCheckFailed as e:
            problems.append(f"peer {name}: {e}")
            continue
        if got["unsearchable"]:
            problems.append(f"peer {name}: {got['unsearchable']} collection(s) refuse a search")
        for nd, c in got["counts"].items():
            if c and nd not in found:
                found[nd] = (c, name)
    return found, problems


def preflight(questions, use_peers: bool = False) -> bool:
    """Verify every expected source is visible to THIS process's vector
    store handle, or, for a run with --use-peers (`use_peers`), to an enabled
    peer its answer pass asks (2026-12-12).
    Prints the marker-source chunk counts; returns False if anything
    expected is invisible (then the run's numbers must not be trusted) -
    unless the owner retired it (RETIRED_SOURCES), which is printed with its
    ruling - or if a peer the run asks cannot be read or cannot search.

    Until 2026-12-12 it read this instance's store alone. The first cut of
    the peer half (the same day) asked the enabled peers on every run, while
    this script's answer pass asked none, so a source only a peer held read
    OK and the run could not see it: the peers are asked only when the
    answer pass asks them too, and without --use-peers such a source reads
    MISSING with the peers not asked named."""
    sources = list_sources()  # all collections, [{source, count, department}]
    print(f"\n=== PRE-FLIGHT: corpus visibility from THIS process "
          f"({len(sources)} sources) ===")
    missing = []
    not_here = []
    seen_needles = set()
    for q in questions:
        for nd in _needles(q.expected_source or ""):
            if nd in seen_needles:
                continue
            seen_needles.add(nd)
            hits = [s for s in sources if _matches(nd, s["source"])]
            total = sum(s["count"] for s in hits)
            depts = ",".join(sorted({s["department"] for s in hits})) or "-"
            if not hits and nd in RETIRED_SOURCES:
                print(f"  RETIRED {nd:<44} {RETIRED_SOURCES[nd]}")
                continue
            if hits and nd in RETIRED_SOURCES:
                print(f"  WARNING {nd} is listed as RETIRED but is in the corpus "
                      f"again - take it out of RETIRED_SOURCES")
            if hits:
                print(f"  OK  {nd:<44} chunks={total:<5} depts={depts}")
            else:
                not_here.append(nd)
    peers = _enabled_peers()
    if use_peers and peers:
        print(f"=== PRE-FLIGHT: the {len(peers)} enabled peer(s) the answer pass asks "
              f"(--use-peers; {len(not_here)} expected source(s) not in this store) ===")
        found, problems = _peer_preflight(not_here)
    else:
        found, problems = {}, []
    for nd in not_here:
        if nd in found:
            c, name = found[nd]
            print(f"  OK  {nd:<44} chunks={c:<5} peer={name}")
        else:
            print(f"  MISSING {nd:<44} chunks=0     depts=-")
            missing.append(nd)
    if missing and peers and not use_peers:
        print(f"  (not asked: the {len(peers)} enabled peer(s). This run's answer pass "
              f"asks no peer; --use-peers asks them, there and here, as the in-app "
              f"run's use_peers does)")
    for pr in problems:
        print(f"  PEER    {pr}")
    if problems:
        print(f"\nPRE-FLIGHT FAILED: {len(problems)} peer(s) the answer pass asks could not "
              f"be read or cannot search. The run would go on without them silently, so "
              f"its numbers would NOT count. Aborting.")
        return False
    if missing:
        print(f"\nPRE-FLIGHT FAILED: {len(missing)} expected source(s) invisible "
              f"to this process: {missing}")
        print("Numbers from this run would NOT count. Aborting.")
        return False
    print("pre-flight clean: every expected source is visible"
          + (", here or in an enabled peer." if use_peers and peers else "."))

    # KNN HEALTH PROBE. The visibility check above is col.get, and a get can
    # answer while a search cannot: on the embedded store of 2026-08 a
    # collection's HNSW index stayed dead to search for weeks while every get
    # was green - knn refused even k=1, every layer failed open, the eval ran
    # WITHOUT that collection, and the score moved with nothing errored. On
    # Postgres (2026-12-01) a get and a search read the same rows, but a
    # search can still fail where a get does not (the pgvector extension
    # gone, a vector of another width). Visibility is not retrievability:
    # probe every non-empty collection with an actual search (using one of
    # its own stored embeddings, so the probe cannot fail on dimension) and
    # refuse to measure if any collection cannot search.
    from app.database import client
    print("=== PRE-FLIGHT 2: knn search health per collection ===")
    broken = []
    for col in client.list_collections():
        n = col.count()
        if not n:
            continue
        try:
            got = col.get(limit=1, include=["embeddings"])
            # NEVER `or` on this: the store returns embeddings as a numpy
            # array, and bool(ndarray) raises - which made THIS probe report
            # every healthy collection as BROKEN on its first live run (the
            # suite's stand-in returned a list). Mirror the app's own
            # `is not None` handling (database.py rescue leg).
            embs = got.get("embeddings")
            emb = (list(embs[0]) if embs is not None and len(embs)
                   else [0.0] * 768)
            col.query(query_embeddings=[emb], n_results=min(5, n))
            print(f"  OK      {col.name:<24} ({n} chunks)")
        except Exception as e:
            print(f"  BROKEN  {col.name:<24} ({n} chunks): {e}")
            broken.append(col.name)
    if broken:
        print(f"\nPRE-FLIGHT FAILED: {len(broken)} collection(s) refuse knn search "
              f"({broken}). Retrieval would silently run WITHOUT them. Find why "
              f"(the backend's log names the error) before measuring.")
        return False
    print("knn probe clean: every non-empty collection can actually search.")
    return True


def _pass_metrics(rows: list[dict]) -> dict:
    """Aggregate one answer pass. Module-level so the math is unit-testable.

    Emits BOTH raw and error-ADJUSTED numbers. An errored answer (writer API
    failure) auto-fails the raw score - correct for product honesty, the user
    got nothing - but a "noise band" built on raw scores conflates model
    nondeterminism with API availability: repeated passes have been observed
    tracking writer-API error bursts in exact arithmetic proportion. The
    adjusted numbers exclude errored rows entirely (from numerator AND
    denominator), isolating the model term. Two numbers, never blended:
    raw = what a user experienced, adjusted = what the model knows.

    The honesty cohort carries its OWN aggregate, never the tuned headline -
    a surface cohort wearing the tuned label the hour its category exists is
    the failure this split prevents.
    """
    def pct(num, den):
        return round(100 * num / den, 1) if den else None

    def split(pred):
        sub = [r for r in rows if pred(r)]
        ok = [r for r in sub if not r["errored"]]
        return (pct(sum(1 for r in sub if r["score"] == 1),
                    sum(1 for r in sub if r["score"] is not None)),
                pct(sum(1 for r in ok if r["score"] == 1),
                    sum(1 for r in ok if r["score"] is not None)))

    # Which rows count on the quality axes is the trust panel's rule, one rule
    # (app.trust_panel.counts_on_quality_axes, 2026-12-12): every graded row
    # but the cohorts with their own rubric, tuned and holdout alike.
    tuned, tuned_adj = split(lambda r: not r["holdout"]
                             and counts_on_quality_axes(r["cat"]))
    hold, hold_adj = split(lambda r: r["holdout"] and counts_on_quality_axes(r["cat"]))
    hon, hon_adj = split(lambda r: r["cat"] == "honesty")
    # Faithfulness and freshness over EVERY row on the quality axes, holdout
    # included, as the panel counts them. Until 2026-12-12 this counted tuned
    # rows only, so the script and the panel read one run two ways.
    faith_rows = [r for r in rows if counts_on_quality_axes(r["cat"])]
    # Knows-it's-gone checks: a retired-source row stays in its cohort above,
    # graded by its own rubric; counted here as well so an exhibit names how
    # many there were and how many held.
    retired = [r for r in rows if r.get("retired") and r["score"] is not None]
    out = {
        "rows": len(rows),
        "errored": sum(1 for r in rows if r["errored"]),
        "corpus": sorted({r["corpus"] for r in rows if r.get("corpus")}),
        "tuned": tuned, "tuned_adj": tuned_adj,
        "holdout": hold, "holdout_adj": hold_adj,
        "honesty": hon, "honesty_adj": hon_adj,
        "retired_passed": sum(1 for r in retired if r["score"] == 1),
        "retired_scored": len(retired),
        "faith": pct(sum(1 for r in faith_rows if r["faith"] == 1),
                     sum(1 for r in faith_rows if r["faith"] is not None)),
        "fresh": pct(sum(1 for r in faith_rows if r["fresh"] == 1),
                     sum(1 for r in faith_rows if r["fresh"] is not None)),
    }
    for k in ("", "_adj"):
        t, h = out[f"tuned{k}"], out[f"holdout{k}"]
        out[f"gap{k}"] = round(t - h, 1) if t is not None and h is not None else None
    return out


def run_answers(questions, n_results, label="", use_peers=False):
    """A full ANSWER-mode pass, IN THIS PROCESS.

    Why this exists: measuring the answer layer only through the app's HTTP
    eval endpoints means every published answer-layer number is a SINGLE run
    with no idea of its own variance - and repeated identical-configuration
    runs can spread several correctness points. Any delta smaller than that
    spread is noise. This is the tool that makes a claim checkable.

    Deliberately not over HTTP: an access token expires mid-pass, and when
    the poller starts 401ing the driver loses track of which run finished -
    the way two runs end up overlapping and racing each other's
    configuration. In-process means no token, no poller, and the lock this
    script already holds is the only sequencing needed.
    """
    import datetime as _dt
    import uuid as _uuid

    from app.eval_runner import _run_eval_job
    from app.runtime_config import DEFAULT_MODEL, EVAL_JUDGE_MODEL_DEFAULT
    from app.config import get_config
    from app.providers import _provider_for_model
    from app.models import EvalResult

    def _cfg_or_blank(key: str) -> str:
        """A config row that EXISTS but is BLANK must not win the fallback
        chain: a blank `default_model` row otherwise resolves the writer to
        the empty string, every answer errors, and the run reports 0% as
        though that were a measurement. `get_config(key, default)` returns
        the stored empty string rather than the default, so the emptiness
        has to be checked here."""
        return (get_config(key, "") or "").strip()

    model = (_cfg_or_blank("eval_answer_model") or _cfg_or_blank("default_model")
             or DEFAULT_MODEL)
    judge = _cfg_or_blank("eval_judge_model") or EVAL_JUDGE_MODEL_DEFAULT
    if _provider_for_model(model) == _provider_for_model(judge):
        print(f"  ABORT: writer {model} and judge {judge} are the same provider family - "
              f"the scores would be self-graded.")
        return None

    run_id = str(_uuid.uuid4())
    run_at = utcnow().isoformat()
    payload = [{"id": q.id, "question": q.question, "category": q.category,
                "expected_source": q.expected_source, "notes": q.notes,
                "as_level": q.as_level, "holdout": q.holdout or 0,
                "setup_turns": getattr(q, "setup_turns", None)} for q in questions]
    # --use-peers (2026-12-12): the in-app run's use_peers, explicit here; said
    # before the banner, which keeps its form.
    if use_peers:
        print(f"\nNOTE: this answer pass asks the {len(_enabled_peers())} enabled peer(s) "
              f"too (--use-peers).")
    print(f"\n=== ANSWER RUN{' ' + label if label else ''}: {len(payload)} questions | "
          f"writer {model} | judge {judge} | run_id {run_id}", flush=True)

    _run_eval_job(run_id, run_at, payload, model, True, n_results, False,
                  use_peers=use_peers)

    retired_ids = {q.id for q in questions if _retired_ruling(q.expected_source)}
    with get_session() as db:
        rows = [{"score": r.score, "faith": r.faithfulness, "fresh": r.freshness,
                 "cat": r.category, "holdout": r.holdout,
                 "corpus": r.corpus_fingerprint,
                 "retired": r.question_id in retired_ids,
                 "errored": (r.response or "").startswith("[ERROR:")}
                for r in db.query(EvalResult).filter(EvalResult.run_id == run_id).all()]

    out = {"label": label, "run_id": run_id, **_pass_metrics(rows)}
    gone = (f" | knows-it's-gone {out['retired_passed']}/{out['retired_scored']}"
            if out["retired_scored"] else "")
    print(f"  tuned {out['tuned']} | holdout {out['holdout']} | GAP {out['gap']} | "
          f"faith {out['faith']} | fresh {out['fresh']} | honesty {out['honesty']}"
          f"{gone} | errored {out['errored']}/{out['rows']}", flush=True)
    if out["errored"]:
        print(f"  ERROR-ADJUSTED (writer-API failures excluded): tuned {out['tuned_adj']} "
              f"| holdout {out['holdout_adj']} | GAP {out['gap_adj']} - the raw line "
              f"includes API availability; this one isolates the model.", flush=True)
    print(f"  corpus {out['corpus'] or ['UNSTAMPED']}", flush=True)
    if len(out["corpus"]) > 1:
        print("  WARNING: the corpus CHANGED mid-pass (the watcher re-ingested while "
              "this ran) - these rows did not all measure the same thing.", flush=True)
    return out


def run_cohort(questions, top_k, misses_only, label="", stamp=False):
    """One retrieval pass over the cohort at the CURRENT configuration.

    Factored out of main() so the A/B driver can run it once per arm. Adds
    PER-ARM TIMING (retrieve wall-clock, and the rerank slice of it) and
    ORDERING metrics (nDCG@k, MRR). Recall answers "did the answer come back
    at all"; a reranker is judged on where it PUT it, which recall cannot
    see.
    """
    import app.rerank as rr

    state = rr.status()
    tag = state["model"] if state["enabled"] else "no reranker"
    # MISLABELLED-ARM GUARD: if reranking is ON but the encoder did not load,
    # rerank() silently falls back to retriever order - so the arm would
    # measure the no-reranker system while wearing the reranker's label.
    # Refuse instead of publishing a mislabelled row.
    if state["enabled"] and not state["loaded"]:
        print(f"  ABORT: reranking is on but the model did not load "
              f"({state['error']}). A run now would silently measure the fallback.")
        return None

    # THIS PASS READS THIS INSTANCE'S STORE ALONE (said since 2026-12-12):
    # app.rerank.retrieve never asks a peer; only an answer pass run with
    # --use-peers does. On an instance whose departments live in its peers it
    # measures the hub, not the product, so it says so before its RUN section.
    n_peers = len(_enabled_peers())
    if n_peers:
        print(f"\nNOTE: this retrieval pass reads this instance's own store alone; the "
              f"{n_peers} enabled peer(s) are not asked (an answer pass run with "
              f"--use-peers asks them), so an expected source only a peer holds scores "
              f"as a miss here.")
    print(f"\n=== RUN{' ' + label if label else ''}: {len(questions)} questions, "
          f"top_k={top_k}, retrieval={tag}, pause={PAUSE}s ===", flush=True)

    # Time the rerank slice without reimplementing anything: rerank() is a
    # module global that retrieve() looks up at call time, so wrapping it
    # here measures the real call and leaves behaviour alone.
    real_rerank = rr.rerank
    slice_ms: dict[str, int] = {}
    pool_sizes: list[int] = []
    # The pools the local model scored, counted for the run's record
    # (2026-11-17): the pools whose scoring ran, and of those the ones the
    # tier rule kept off the vendor (the turn's receipt,
    # rerank_hosted_skipped) and the ones a failed provider call left to the
    # local model (rerank_provider "local-fallback" with no tier reason). The
    # local model scored both, whatever the tag above names. A pool nothing
    # scored (rerank_provider "none") is counted as unscored, never as either
    # (_receipt_kind). Counting reads the receipt only; what is scored, sent
    # or refused is rerank's alone.
    counts = {"pools": 0, "tier_rule": 0, "fallback": 0, "unscored": 0}
    local_model = rr.rerank_model()

    def timed_rerank(query, candidates, top_k=None, **kw):
        # **kw: the wrapper must accept whatever retrieve() passes the real
        # rerank (upstream's retrieve() calls it with stats=; a wrapper pinned
        # to the old arity crashes every --ab run - found live upstream
        # 2026-09-05, the first A/B after the stats param landed. Forwarding
        # kwargs makes the class unrepeatable).
        pool_sizes.append(len(candidates))
        # A fresh receipt per call, handed on to a caller that passed its own.
        caller = kw.pop("stats", None)
        receipt: dict = {}
        t0 = time.time()
        out = real_rerank(query, candidates, top_k, stats=receipt, **kw)
        slice_ms["last"] = int((time.time() - t0) * 1000)
        if caller is not None:
            caller.update(receipt)
        kind = _receipt_kind(receipt)
        if kind is not None:
            counts["pools"] += 1
            if kind in counts:
                counts[kind] += 1
        return out

    rr.rerank = timed_rerank

    scored = hits = rank1 = unscored = 0
    per_cat: dict[str, list[int]] = {}
    misses = []
    ndcgs: list[float] = []
    rrs: list[float] = []
    retrieve_times: list[int] = []
    rerank_times: list[int] = []
    try:
        for q in questions:
            query = q.question
            # The run job's own read of the stored turns: a value that is
            # not a JSON list is no history.
            setup = _setup_turns(getattr(q, "setup_turns", None))
            if setup:
                from app.routing import resolve_followup
                query = resolve_followup(q.question, setup)

            slice_ms.pop("last", None)
            t0 = time.time()
            try:
                # At the question's own clearance (2026-11-17), as the answer
                # run retrieves it (eval_runner: user_level=as_level). None is
                # Owner, the trusted caller's default. Without it a row
                # stamped Member or Guest was retrieved at Owner here and at
                # its own level there: two passes, two systems.
                results = retrieve(query, top_k=top_k,
                                   user_level=getattr(q, "as_level", None))
            except RetrievalUnavailable as e:
                # The index is DOWN (an outage - see database.RetrievalUnavailable). Scored,
                # the rest of the pass would count the outage as misses and
                # publish it as a retrieval regression - so the pass aborts
                # like a mislabelled arm: nothing stamped, and an A/B stops
                # with its config restored.
                print(f"  ABORT: retrieval unavailable ({e}) - a pass with the "
                      f"index down measures the outage, not retrieval. Nothing "
                      f"recorded.", flush=True)
                return None
            retrieve_times.append(int((time.time() - t0) * 1000))
            if "last" in slice_ms:
                rerank_times.append(slice_ms["last"])

            sources = [r.get("source", "unknown") for r in results]
            texts = [r.get("text") or "" for r in results]
            hit, rank = _score_retrieval(q.expected_source, sources, texts)
            if hit is None:
                unscored += 1
            else:
                scored += 1
                rels = _relevance(_needles(q.expected_source), sources, texts,
                                  _needle_windows(q.expected_source))
                ndcgs.append(_ndcg(rels))
                rrs.append(_reciprocal_rank(rels))
                cat = per_cat.setdefault(q.category or "?", [0, 0])
                cat[1] += 1
                if hit:
                    hits += 1
                    cat[0] += 1
                    if rank == 1:
                        rank1 += 1
                else:
                    misses.append((q, sources, results))
            if not misses_only and hit is not None:
                mark = f"HIT @{rank}" if hit else "MISS"
                print(f"  [{mark:>7}] {retrieve_times[-1]:>6}ms ({q.category}) "
                      f"{q.question[:66]}", flush=True)
            time.sleep(PAUSE)
    finally:
        rr.rerank = real_rerank

    pct = round(100 * hits / scored, 1) if scored else 0.0
    rt = sorted(retrieve_times)
    kt = sorted(rerank_times)
    out = {
        "label": label or tag, "config": tag,
        "hits": hits, "scored": scored, "pct": pct, "rank1": rank1,
        "unscored": unscored,
        "ndcg": _mean(ndcgs), "mrr": _mean(rrs),
        "retrieve_p50": rt[len(rt) // 2] if rt else None,
        "retrieve_total_s": round(sum(rt) / 1000.0, 1),
        "rerank_p50": kt[len(kt) // 2] if kt else None,
        "pool_avg": round(sum(pool_sizes) / len(pool_sizes), 1) if pool_sizes else None,
        "misses": {q.id for q, _, _ in misses},
        "tier_rule_local": counts["tier_rule"], "tier_rule_pools": counts["pools"],
        "fallback_local": counts["fallback"], "rerank_unscored": counts["unscored"],
    }
    print(f"\n  recall {hits}/{scored} = {pct}%   rank-1 {rank1}/{hits}   "
          f"unscored {unscored}")
    print(f"  nDCG@{top_k} {out['ndcg']}   MRR {out['mrr']}")
    print(f"  retrieve p50 {out['retrieve_p50']}ms   rerank p50 {out['rerank_p50']}ms   "
          f"avg pool {out['pool_avg']}   cohort wall-clock {out['retrieve_total_s']}s")
    # Beside the tag, when the tier rule or a fallback moved any pool to the
    # local model, or a pool went unscored.
    note = _local_scoring_note(state, counts["pools"], counts["tier_rule"],
                               counts["fallback"], local_model,
                               unscored=counts["unscored"])
    if note:
        print(f"  {note}")
    print("  per category:")
    for cat, (h, n) in sorted(per_cat.items()):
        print(f"    {cat:<24} {h}/{n}")
    if misses:
        print(f"\n  MISSES ({len(misses)}):")
        for q, sources, results in misses:
            print(f"    Q{q.id} ({q.category}): {q.question[:76]}")
            print(f"        expected: {q.expected_source}")
            for i, r in enumerate(results, 1):
                print(f"        {i}. {r.get('source', '?'):<34} "
                      f"rerank={r.get('rerank_score')}")

    # Stamp the panel ONLY for a plain single-configuration run. An A/B arm
    # is an experiment, and writing an arm's number into rag_metrics.json
    # would publish "the system's recall" as whatever the last arm happened
    # to be.
    if stamp and scored:
        import datetime as _dt
        from app.eval_runner import _persist_rag_metric
        _persist_rag_metric("script:eval_retrieval",
                            utcnow().isoformat(),
                            {"pct": pct, "hits": hits, "total": scored})
        print(f"  stamped data/rag_metrics.json (run_id script:eval_retrieval)")
    return out


def run_ab(questions, top_k, misses_only, arms: list[str] | None = None):
    """Every arm over the SAME cohort and corpus, retrieval the only
    variable. `arms` filters AB_CONFIGS by label (an adjudicated arm need not
    re-run); order and same-pass discipline are preserved for whatever
    remains."""
    import app.rerank as rr
    from app.config import get_config, set_config

    configs = AB_CONFIGS
    if arms:
        unknown = set(arms) - {label for label, _ in AB_CONFIGS}
        if unknown:
            print(f"ABORT: unknown arm label(s) {sorted(unknown)} - "
                  f"valid: {[label for label, _ in AB_CONFIGS]}")
            return None
        configs = [(label, cfg) for label, cfg in AB_CONFIGS if label in arms]

    # Snapshot the UNION of keys any arm flips - restoring a subset would
    # leave a later-added key stuck on the last arm's value after the run.
    # A key with no row snapshots as "" and is written back as a blank row
    # (2026-11-17, read for the provider pin): rerank.py's _cfg reads blank
    # as unset, so the key reads its env default after the run exactly as
    # the absent row did.
    all_keys = sorted({k for _, cfg in AB_CONFIGS for k in cfg})
    prior = {k: get_config(k, "") for k in all_keys}
    results = []
    try:
        for label, cfg in configs:
            for k, v in cfg.items():
                set_config(k, v)
            # Evict the cached encoder so a model change actually LOADS the
            # new model instead of serving the previous one under a new
            # label.
            rr._encoders.clear()
            rr._load_errors.clear()
            out = run_cohort(questions, top_k, misses_only, label=label)
            if out is None:
                return None
            results.append(out)
    finally:
        for k, v in prior.items():
            set_config(k, v)
        rr._encoders.clear()
        rr._load_errors.clear()
        print(f"\nconfig restored: {prior}")

    print("\n=== A/B RESULT (same cohort, same corpus, retrieval is the only variable) ===")
    print(f"  {'arm':<14} {'recall':>13} {'rank-1':>7} {'nDCG':>7} {'MRR':>7} "
          f"{'rerank p50':>11} {'cohort':>9}")
    for r in results:
        print(f"  {r['label']:<14} {r['hits']:>4}/{r['scored']:<3} {r['pct']:>5}% "
              f"{r['rank1']:>7} {str(r['ndcg']):>7} {str(r['mrr']):>7} "
              f"{str(r['rerank_p50']) + 'ms':>11} {str(r['retrieve_total_s']) + 's':>9}")
    # Pairwise deltas: every arm vs the first (the no-reranker floor), plus
    # each later reranker arm vs the arm before it (the decision pair -
    # rescued/broke between two reranker arms is the accuracy half of a
    # cheaper-arm call).
    def _delta(a, b):
        d_recall = round(b["pct"] - a["pct"], 1)
        d_ndcg = round((b["ndcg"] or 0) - (a["ndcg"] or 0), 4)
        d_time = round(b["retrieve_total_s"] - a["retrieve_total_s"], 1)
        print(f"\n  {b['label']} vs {a['label']}: recall {d_recall:+}pp, "
              f"nDCG {d_ndcg:+}, wall-clock {d_time:+}s over {b['scored']} questions")
        gained = a["misses"] - b["misses"]
        lost = b["misses"] - a["misses"]
        print(f"  questions {b['label']} RESCUED: {sorted(gained) or 'none'}")
        print(f"  questions {b['label']} BROKE:   {sorted(lost) or 'none'}")

    for later in results[1:]:
        _delta(results[0], later)
    for a, b in zip(results[1:], results[2:]):
        _delta(a, b)
    if len(results) > 1:
        print("\n  Retrieval is deterministic, so these deltas need no noise band - "
              "the same arm re-run returns the same set. TIMING is not deterministic; "
              "read the ms columns as this box's load today, not as constants.")
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top-k", type=int, default=5,
                    help="kept after rerank (5 = the in-app default, baseline-comparable)")
    ap.add_argument("--misses-only", action="store_true",
                    help="only print the per-miss detail, skip per-question lines")
    ap.add_argument("--answers", action="store_true",
                    help="run the ANSWER layer in-process (writer + judges), not just "
                         "retrieval. Retrieval is deterministic; the answer layer is not, "
                         "which is what --repeat is for.")
    ap.add_argument("--ab", action="store_true",
                    help="run the cohort under EACH retrieval arm in AB_CONFIGS in turn, "
                         "flipping the live config keys and restoring them afterwards. "
                         "Retrieval-only; combine with nothing else - the answer layer "
                         "has its own driver.")
    ap.add_argument("--arms", default="",
                    help="comma-separated AB_CONFIGS labels to run (with --ab). An "
                         "adjudicated arm need not re-run; the pass stays same-corpus "
                         "for whatever is listed. Empty = all arms.")
    ap.add_argument("--repeat", type=int, default=1,
                    help="repeat the answer pass N times to establish this instance's own "
                         "NOISE BAND. Repeating retrieval is pointless (identical every "
                         "time); repeating the answer layer is the only way to know whether "
                         "a delta is real.")
    ap.add_argument("--use-peers", action="store_true",
                    help="the answer pass asks every enabled peer too, as the in-app run's "
                         "use_peers does, and the pre-flight then counts a source an enabled "
                         "peer holds and fails on a peer it cannot read. Off by default: the "
                         "pass and the pre-flight read this instance alone. With --answers "
                         "only: the retrieval pass never asks a peer.")
    args = ap.parse_args()
    if args.use_peers and not args.answers:
        print("--use-peers applies to the answer pass (--answers): the retrieval pass "
              "reads this instance's own store alone.")
        return 2

    questions = fetch_questions()
    if not questions:
        print("No eval questions in the DB.")
        return 1

    if not preflight(questions, use_peers=args.use_peers):
        return 2

    if args.answers:
        passes = [p for p in (run_answers(questions, args.top_k,
                                          label=(f"pass {i + 1}/{args.repeat}"
                                                 if args.repeat > 1 else ""),
                                          use_peers=args.use_peers)
                              for i in range(max(1, args.repeat))) if p]
        if not passes:
            return 2
        if len(passes) > 1:
            print("\n=== NOISE BAND (identical configuration, repeated) ===")
            print("  A delta is only claimable if it clears the spread a configuration "
                  "shows against ITSELF.")
            # "Identical configuration" is a claim about the CORPUS too. If
            # the passes did not all see the same corpus, the spread below is
            # not a noise band - it is noise plus corpus drift, and it
            # understates neither honestly.
            corpora = sorted({c for p in passes for c in (p.get("corpus") or [])})
            if len(corpora) > 1:
                print(f"  WARNING: passes did NOT share one corpus ({len(corpora)} distinct "
                      f"fingerprints: {corpora}). The spread below is noise PLUS corpus "
                      f"drift and must not be quoted as this instance's noise band.")
            elif corpora:
                print(f"  corpus (all passes): {corpora[0]}")
            for key, name in (("tuned", "tuned"), ("holdout", "holdout"),
                              ("gap", "GAP"), ("honesty", "honesty")):
                vals = [p[key] for p in passes if p.get(key) is not None]
                if not vals:
                    continue
                spread = round(max(vals) - min(vals), 1)
                mean = round(sum(vals) / len(vals), 1)
                print(f"    {name:<8} mean {mean:>6}  range {min(vals)}-{max(vals)}  "
                      f"spread {spread} across {len(vals)} runs")
            # The raw band above conflates model nondeterminism with API
            # availability. When any pass carried errors, also report the
            # band with errored rows excluded - the model term alone.
            if any(p["errored"] for p in passes):
                print("  --- ERROR-ADJUSTED band (writer-API failures excluded) ---")
                print(f"    errored per pass: {[p['errored'] for p in passes]}")
                for key, name in (("tuned_adj", "tuned"), ("holdout_adj", "holdout"),
                                  ("gap_adj", "GAP")):
                    vals = [p[key] for p in passes if p.get(key) is not None]
                    if not vals:
                        continue
                    spread = round(max(vals) - min(vals), 1)
                    mean = round(sum(vals) / len(vals), 1)
                    print(f"    {name:<8} mean {mean:>6}  range {min(vals)}-{max(vals)}  "
                          f"spread {spread} across {len(vals)} runs")
        return 0

    if args.ab:
        arms = [a.strip() for a in args.arms.split(",") if a.strip()] or None
        return 0 if run_ab(questions, args.top_k, args.misses_only, arms=arms) else 2

    # Single-configuration run: this is the one whose number is panel-worthy,
    # so it stamps. An A/B arm never does (see run_cohort's stamp guard).
    out = run_cohort(questions, args.top_k, args.misses_only, stamp=True)
    return 0 if out else 2


def _held_main() -> int:
    """main() under the eval hold (the module docstring's last note): taken
    before any pass stamps its corpus, given back however the run ends."""
    from az_core import eval_hold
    from az_core.env_num import env_int
    holder = ("scripts/eval_retrieval.py " + " ".join(sys.argv[1:])).strip()
    try:
        with eval_hold.hold(holder, wait_seconds=env_int("EVAL_HOLD_WAIT_SECONDS", "1800"),
                            say=print):
            print(f"eval hold: taken ({holder}); corpus writes wait until this run ends")
            return main()
    except eval_hold.HoldRefused as e:
        print(f"ABORT: the eval hold was not taken ({e}). Nothing ran.")
        return 4


if __name__ == "__main__":
    if not _acquire_lock():
        sys.exit(3)
    try:
        sys.stdout = _Tee(REPORT_PATH)
        rc = _held_main()
    finally:
        try:
            os.remove(LOCK_PATH)
        except OSError:
            pass
    sys.exit(rc)
