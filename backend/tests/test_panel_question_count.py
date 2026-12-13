"""The panel's question count reads the one rule (2026-12-13).

derive_trust_panel holds a complete run to `n_other_q` rows on the quality
axes. The core computed it by hand (every question minus the honesty and the
injection counts) while `rest`, the rows it is compared with, reads
app.trust_panel.counts_on_quality_axes. The two agree only while the
own-rubric cohorts are exactly those two: a cohort added to
OWN_RUBRIC_COHORTS would make every run read incomplete and the panel go
blank. It now counts by the rule.

Read on the way, and left as it is: `question_set.total` (the admin Trust
tab's "N questions (M honesty traps)") is the questions behind the panel's
numbers, the quality-axis ones plus honesty. The injection cohort feeds no
number on the panel, so leaving it out is meant.

FIX (fails on the code before):
  - a run complete on the quality axes reads complete when the bank holds a
    question of a cohort the rule leaves out
CONTROL (passes before and after):
  - question_set.total is the quality-axis questions plus honesty
"""
import app.trust_panel as tp
from app.db import get_session
from app.models import EvalQuestion, EvalResult
from tests.test_trust_panel import _ensure_questions, _row

_RUN = "pq-own-rubric"


def _seed_complete_run(db, n_other, n_honesty, run_at):
    for i in range(n_other):
        db.add(_row(_RUN, i, run_at, score=1, faithfulness=1, freshness=1,
                    retrieval_hit=1, holdout=0))
    for i in range(n_honesty):
        db.add(EvalResult(run_id=_RUN, question_id=60_000 + i, question_text=f"h{i}",
                          category="honesty", response="r", score=1, answer_model="w1",
                          corpus_fingerprint="src=2;chunks=9;sha=abcdef123456",
                          judge_instrument="inst-1", run_setup="setup-1", run_at=run_at))


def _cleanup():
    with get_session() as db:
        db.query(EvalResult).filter(EvalResult.run_id == _RUN).delete()
        db.query(EvalQuestion).filter(EvalQuestion.category == "self-graded").delete()
        db.commit()
    tp.clear_trust_cache()


def test_fix_a_cohort_the_rule_leaves_out_does_not_blank_the_panel(client, monkeypatch):
    monkeypatch.setattr(tp, "OWN_RUBRIC_COHORTS",
                        frozenset({"honesty", "injection", "self-graded"}))
    tp.clear_trust_cache()
    try:
        with get_session() as db:
            n_other, n_honesty = _ensure_questions(db)   # counted before the new question
            db.add(EvalQuestion(question="PQ grades itself", category="self-graded",
                                notes="own rubric", created_at="2026-12-13"))
            _seed_complete_run(db, n_other, n_honesty, "2026-12-13T03:00:00")
            db.commit()
        panel = tp.derive_trust_panel(admin=True)
        assert panel["available"] is True
        assert panel["faithfulness"]["scored"] == n_other      # this run is the newest complete
        assert panel["provenance"]["question_set"]["total"] == n_other + n_honesty
    finally:
        _cleanup()


def test_control_question_set_total_is_quality_questions_plus_honesty(client):
    tp.clear_trust_cache()
    try:
        with get_session() as db:
            n_other, n_honesty = _ensure_questions(db)
            n_injection = db.query(EvalQuestion).filter(
                EvalQuestion.category == "injection").count()
            total_bank = db.query(EvalQuestion).count()
            _seed_complete_run(db, n_other, n_honesty, "2026-12-13T03:30:00")
            db.commit()
        qs = tp.derive_trust_panel(admin=True)["provenance"]["question_set"]
        assert qs["total"] == n_other + n_honesty == total_bank - n_injection
        assert qs["honesty"] == n_honesty
    finally:
        _cleanup()
