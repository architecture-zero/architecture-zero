"""One rule for which rows the answer-quality axes count (2026-12-12).

The eval script (scripts/eval_retrieval.py, _pass_metrics) counted
faithfulness and freshness over TUNED rows only; the trust panel
(app/trust_panel.py) counted every graded row but the honesty and injection
cohorts, holdout included. So one run read two ways: a re-baseline pass read
91.7 in the script and 94.1 on the panel. Faithfulness and freshness are
graded on every answer - the holdout split exists for correctness - so the
panel's rule is the one, and both now read it from
app.trust_panel.counts_on_quality_axes.

FIX (fails on the code before):
  - the script counts holdout rows on faithfulness and freshness
  - for one stored run, the script's faithfulness and freshness equal the
    panel's, row for row
  - the rule lives in one place and both read it
  - a held-out honesty row counts on honesty alone, as on the panel
CONTROL (passes before and after):
  - honesty rows never count on tuned correctness, faithfulness or freshness
  - correctness's tuned and holdout figures are what they were
"""
import os
import sys

import app.trust_panel as tp
from app.db import get_session
from app.models import EvalResult
from tests.test_trust_panel import _ensure_questions, _row

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
import eval_retrieval as ev  # noqa: E402


def _m(score, cat="general", holdout=0, faith=None, fresh=None):
    return {"score": score, "cat": cat, "holdout": holdout, "errored": False,
            "faith": faith, "fresh": fresh, "corpus": "c"}


def test_fix_the_script_counts_holdout_rows_on_faithfulness_and_freshness():
    rows = [_m(1, faith=1, fresh=1), _m(1, faith=1, fresh=1),
            _m(1, holdout=1, faith=0, fresh=0), _m(0, holdout=1, faith=0, fresh=1)]
    m = ev._pass_metrics(rows)
    assert m["faith"] == 50.0            # 2 of 4; tuned rows alone read 100.0
    assert m["fresh"] == 75.0            # 3 of 4


def test_control_honesty_rows_never_count_on_tuned_faithfulness_or_freshness():
    rows = [_m(1, faith=1, fresh=1), _m(0, cat="honesty", faith=0, fresh=0)]
    m = ev._pass_metrics(rows)
    assert m["faith"] == m["fresh"] == m["tuned"] == 100.0
    assert m["honesty"] == 0.0


def test_fix_a_holdout_honesty_row_counts_on_honesty_alone():
    """The panel never counted an honesty row on the holdout figure; the
    script did, when an honesty question was held out. Now neither does."""
    rows = [_m(1, faith=1, fresh=1), _m(1, holdout=1),
            _m(0, cat="honesty", holdout=1, faith=0, fresh=0)]
    m = ev._pass_metrics(rows)
    assert m["holdout"] == 100.0         # the honesty row's 0 is not in it
    assert m["honesty"] == 0.0


def test_control_correctness_tuned_and_holdout_are_unchanged():
    rows = [_m(1), _m(0), _m(1), _m(1, holdout=1), _m(0, holdout=1)]
    m = ev._pass_metrics(rows)
    assert m["tuned"] == round(100 * 2 / 3, 1) and m["holdout"] == 50.0


def test_fix_the_rule_lives_in_one_place():
    assert ev.counts_on_quality_axes is tp.counts_on_quality_axes
    assert tp.OWN_RUBRIC_COHORTS == {"honesty", "injection"}
    assert tp.counts_on_quality_axes("general") and tp.counts_on_quality_axes(None)
    assert not tp.counts_on_quality_axes("honesty")
    assert not tp.counts_on_quality_axes("injection")


def test_fix_one_stored_run_reads_the_same_in_the_script_and_on_the_panel(client):
    """A complete run whose holdout rows fail faithfulness and freshness:
    the panel's latest run and the script's tally of the same rows agree."""
    tp.clear_trust_cache()
    with get_session() as db:
        n_other, n_honesty = _ensure_questions(db)
        verdicts = [dict(score=1, faithfulness=1, freshness=1, holdout=0),
                    dict(score=1, faithfulness=1, freshness=0, holdout=0),
                    dict(score=1, faithfulness=0, freshness=0, holdout=1),
                    dict(score=0, faithfulness=0, freshness=1, holdout=1)]
        for i in range(n_other):
            vals = verdicts[i % len(verdicts)]
            db.add(_row("one-tally", i, "2026-12-12T20:00:00", retrieval_hit=1, **vals))
        for i in range(n_honesty):
            db.add(EvalResult(run_id="one-tally", question_id=30_000 + i,
                              question_text=f"h{i}", category="honesty", response="r",
                              score=1, faithfulness=0, freshness=0, answer_model="w1",
                              corpus_fingerprint="src=2;chunks=9;sha=abcdef123456",
                              judge_instrument="inst-1", run_setup="setup-1",
                              run_at="2026-12-12T20:00:00"))
        db.commit()
        stored = [{"score": r.score, "faith": r.faithfulness, "fresh": r.freshness,
                   "cat": r.category, "holdout": r.holdout, "errored": False,
                   "corpus": r.corpus_fingerprint}
                  for r in db.query(EvalResult).filter(EvalResult.run_id == "one-tally").all()]
    panel = tp.derive_trust_panel(admin=True)
    script = ev._pass_metrics(stored)
    # Each band carries its newest run's rows: this run, the newest stored.
    faith, fresh = panel["faithfulness"], panel["freshness"]
    assert faith["scored"] == fresh["scored"] == n_other   # every graded row, holdout included
    assert round(100 * faith["passed"] / faith["scored"], 1) == script["faith"]
    assert round(100 * fresh["passed"] / fresh["scored"], 1) == script["fresh"]
