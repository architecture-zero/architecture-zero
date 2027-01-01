"""A question about one entry of a dated log is graded against that entry
(2026-12-31), not against the whole file.

The key named the file alone, so any entry of it that retrieval returned scored a
hit. An entry written later about the same question - a note that the question was
asked, say - passed for the one that answers it, and recall read higher than the
retrieval was.

FIX:
  - "@YYYY-MM-DD", "@YYYY-MM-DD..YYYY-MM-DD" and "@recent:N" after the file admit
    only a chunk whose own heading date is in the window, in recall and in nDCG
  - a qualified key scored without the chunks' texts raises, and so does a
    malformed qualifier; the admin routes refuse one before it is stored
  - a run with peers keeps the texts beside the sources, peers' pieces included
CONTROL:
  - a key with no qualifier scores as it did, and a file whose name holds an "@"
    is still a file name
"""
import ast
import inspect
import json
import os
import pathlib
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))

from app import eval_runner as er  # noqa: E402
import eval_retrieval as ev  # noqa: E402

LOG = "internal/work-log.md"
ASKED_ABOUT = "## 2026-07-07 - the entry the question is about\nbody"
LATER = "## 2026-12-19 - an entry about the question itself\nbody"
PREAMBLE = "# Work log\nthe file's lead text, no dated heading"
SEED = pathlib.Path(__file__).resolve().parents[1] / "eval-questions.json"


def test_the_needle_is_the_file_and_the_alternates_stay():
    assert er._needles(f"local:{LOG}@2026-07-07") == [LOG]
    assert er._needles(f"local:{LOG}@2026-07-01..2026-07-15") == [LOG]
    # "@recent:N" holds a colon: the qualifier goes before the scheme split.
    assert er._needles(f"local:{LOG}@recent:7|local:handbook/now.md") == [LOG, "handbook/now.md"]
    assert er._needles(f"{LOG}@recent:7") == [LOG]


def test_a_dated_key_skips_a_later_entry_about_the_question():
    key = f"local:{LOG}@2026-07-07"
    assert er._score_retrieval(key, [LOG, "plan.md", LOG], [LATER, "x", ASKED_ABOUT]) == (1, 3)
    assert er._score_retrieval(key, [LOG, "plan.md"], [LATER, "x"]) == (0, None)


def test_a_chunk_with_no_dated_heading_of_its_own_never_satisfies_a_dated_key():
    key = f"{LOG}@2026-07-07"
    assert er._score_retrieval(key, [LOG], [PREAMBLE]) == (0, None)
    assert er._score_retrieval(key, [LOG], ["lead text\n" + ASKED_ABOUT]) == (0, None)


def test_a_span_includes_both_ends():
    key = f"{LOG}@2026-07-07..2026-07-08"
    assert er._score_retrieval(key, [LOG], ["## 2026-07-08 - x"]) == (1, 1)
    assert er._score_retrieval(key, [LOG], ["## 2026-07-09 - x"]) == (0, None)


def test_recent_counts_the_newest_entries_and_an_undated_alternate_whole():
    key, today = f"{LOG}@recent:7|handbook/now.md", date(2026, 12, 19)
    assert er._score_retrieval(key, [LOG], ["## 2026-12-14 - x"], today=today) == (1, 1)
    assert er._score_retrieval(key, [LOG], [ASKED_ABOUT], today=today) == (0, None)
    # One day of slack each way: a log kept in local dates, a clock in UTC.
    assert er._score_retrieval(key, [LOG], ["## 2026-12-20 - x"], today=today) == (1, 1)
    assert er._score_retrieval(key, ["handbook/now.md"], ["anything"], today=today) == (1, 1)


def test_control_an_unqualified_key_scores_as_it_did():
    assert er._score_retrieval("local:plan.md", ["x.md", "plan.md"]) == (1, 2)
    assert er._score_retrieval("local:plan.md", ["x.md"]) == (0, None)
    assert er._score_retrieval("local:plan.md", ["x.md", "plan.md"], ["a", "b"]) == (1, 2)


def test_control_a_file_name_that_holds_an_at_sign_is_a_file_name():
    assert er._needles("team@home.md") == ["team@home.md"]
    assert er._score_retrieval("team@home.md", ["team@home.md"]) == (1, 1)


def test_a_dated_key_without_texts_and_a_malformed_qualifier_raise():
    with pytest.raises(ValueError):
        er._score_retrieval(f"{LOG}@2026-07-07", [LOG])
    for bad in ("@2026-07-08..2026-07-01", "@2026-7-1", "@2026-07-1", "@2026-13-01", "@recent", "@recent:", "@recent:x"):
        with pytest.raises(ValueError):
            er._score_retrieval(f"{LOG}{bad}", [LOG], [ASKED_ABOUT])


def test_ndcg_relevance_reads_the_same_rule():
    key = f"{LOG}@2026-07-07"
    assert ev._relevance(er._needles(key), [LOG, LOG], [LATER, ASKED_ABOUT], er._needle_windows(key)) == [0, 1]
    assert ev._relevance(er._needles(key), [LOG, LOG]) == [1, 1]


def test_the_run_keeps_one_text_for_every_source():
    """Both lists grow together in the run: the local pieces, then each peer's.
    A source with no text beside it would grade the wrong chunk."""
    names = {"retrieved_sources": [], "retrieved_texts": []}
    for n in ast.walk(ast.parse(inspect.getsource(er))):
        if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "append" and getattr(n.func.value, "id", "") in names:
            names[n.func.value.id].append(n.lineno)
    assert len(names["retrieved_sources"]) == len(names["retrieved_texts"]) == 1, names
    assert names["retrieved_texts"][0] == names["retrieved_sources"][0] + 1


def test_the_routes_refuse_a_qualifier_the_scorer_cannot_read(client, admin_headers):
    body = {"question": "What did the log say in July?", "category": "history", "notes": "n"}
    r = client.post("/api/admin/evals/questions", headers=admin_headers,
                    json={**body, "expected_source": f"{LOG}@2026-7-1"})
    assert r.status_code == 400 and "@YYYY-MM-DD" in r.json()["detail"], r.text
    r = client.post("/api/admin/evals/questions", headers=admin_headers,
                    json={**body, "expected_source": f"{LOG}@2026-07-01"})
    assert r.status_code == 200, r.text
    url = "/api/admin/evals/questions/%d" % r.json()["id"]
    assert client.patch(url, headers=admin_headers, json={"expected_source": f"{LOG}@recent:x"}).status_code == 400
    assert client.patch(url, headers=admin_headers, json={"expected_source": f"{LOG}@recent:7"}).status_code == 200
    assert client.delete(url, headers=admin_headers).status_code == 200


def test_every_seeded_key_on_the_dated_log_names_its_entries():
    """The class guard: the sample log is cut by dated entry, so a seeded row
    keyed to all of it grades any entry as the answer."""
    rows = json.loads(SEED.read_text(encoding="utf-8"))
    keys = [p.strip() for r in rows for p in (r.get("expected_source") or "").split("|") if "session-log.md" in p]
    assert keys and [k for k in keys if "@" not in k] == []
    for r in rows:
        er._needle_windows(r.get("expected_source"))
