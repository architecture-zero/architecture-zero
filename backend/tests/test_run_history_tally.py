"""The in-app run history counts the answer-quality axes the panel's way (2026-12-13).

GET /api/admin/evals/runs (routers/evals.py, list_eval_runs) counted
faithfulness and freshness over TUNED rows only: its holdout branch returned
before those two counts. The trust panel and the eval script count every
graded row but the cohorts with their own rubric, holdout included (one rule
since 2026-12-12, app.trust_panel.counts_on_quality_axes). So one stored run
read a third way in the admin's run list. Faithfulness and freshness are
graded on every answer; the holdout split exists for correctness.

FIX (fails on the code before):
  - the run history counts holdout rows on faithfulness and freshness
  - for one stored complete run, the run history's faithfulness and freshness
    equal the panel's, row for row
  - the run history reads the one rule: a cohort added to OWN_RUBRIC_COHORTS
    leaves its axes there too
CONTROL (passes before and after):
  - honesty and injection rows count only on their own aggregates
  - correctness's tuned and holdout figures are what they were
"""
import app.routers.evals as evals_router
import app.trust_panel as tp
from app.db import get_session
from app.models import EvalResult
from tests.test_trust_panel import _ensure_questions, _row


def _add(db, run_id, i, category="general", **vals):
    db.add(EvalResult(run_id=run_id, question_id=40_000 + i, question_text=f"rh{i}",
                      category=category, response="a", answer_model="w1",
                      run_at="2026-12-13T01:00:00", **vals))


def _run(client, headers, run_id):
    runs = client.get("/api/admin/evals/runs", headers=headers).json()["runs"]
    return next(x for x in runs if x["run_id"] == run_id)


def _drop(run_id):
    with get_session() as db:
        db.query(EvalResult).filter(EvalResult.run_id == run_id).delete()
        db.commit()


def test_fix_the_run_history_counts_holdout_rows_on_faithfulness_and_freshness(
        client, admin_headers):
    rid = "rh-holdout-axes"
    try:
        with get_session() as db:
            _add(db, rid, 0, score=1, faithfulness=1, freshness=1, holdout=0)
            _add(db, rid, 1, score=1, faithfulness=1, freshness=1, holdout=0)
            _add(db, rid, 2, score=1, faithfulness=0, freshness=0, holdout=1)
            _add(db, rid, 3, score=0, faithfulness=0, freshness=1, holdout=1)
            db.commit()
        run = _run(client, admin_headers, rid)
        assert run["faith_scored"] == 4 and run["faith_passed"] == 2
        assert run["faithful_pct"] == 50.0      # tuned rows alone read 100.0
        assert run["fresh_scored"] == 4 and run["fresh_passed"] == 3
        assert run["fresh_pct"] == 75.0
    finally:
        _drop(rid)


def test_fix_one_stored_run_reads_the_same_in_the_run_history_and_on_the_panel(
        client, admin_headers):
    """A complete run whose holdout rows fail faithfulness and freshness: the
    panel's latest run and the run history's entry for it agree."""
    rid = "rh-same-as-panel"
    tp.clear_trust_cache()
    try:
        with get_session() as db:
            n_other, n_honesty = _ensure_questions(db)
            verdicts = [dict(score=1, faithfulness=1, freshness=1, holdout=0),
                        dict(score=1, faithfulness=1, freshness=0, holdout=0),
                        dict(score=1, faithfulness=0, freshness=0, holdout=1),
                        dict(score=0, faithfulness=0, freshness=1, holdout=1)]
            for i in range(n_other):
                db.add(_row(rid, i, "2026-12-13T02:00:00", retrieval_hit=1,
                            **verdicts[i % len(verdicts)]))
            for i in range(n_honesty):
                db.add(EvalResult(run_id=rid, question_id=50_000 + i,
                                  question_text=f"h{i}", category="honesty", response="r",
                                  score=1, faithfulness=0, freshness=0, answer_model="w1",
                                  corpus_fingerprint="src=2;chunks=9;sha=abcdef123456",
                                  judge_instrument="inst-1", run_setup="setup-1",
                                  run_at="2026-12-13T02:00:00"))
            db.commit()
        panel = tp.derive_trust_panel(admin=True)
        run = _run(client, admin_headers, rid)
        # Each band carries its newest run's rows: this run, the newest stored.
        assert panel["faithfulness"]["scored"] == run["faith_scored"] == n_other
        assert panel["faithfulness"]["passed"] == run["faith_passed"]
        assert panel["freshness"]["scored"] == run["fresh_scored"] == n_other
        assert panel["freshness"]["passed"] == run["fresh_passed"]
        assert panel["correctness"]["passed"] == run["passed"]
        assert panel["holdout"]["passed"] == run["holdout_passed"]
    finally:
        _drop(rid)
        tp.clear_trust_cache()


def test_fix_the_run_history_reads_the_one_rule(client, admin_headers, monkeypatch):
    assert evals_router.counts_on_quality_axes is tp.counts_on_quality_axes
    monkeypatch.setattr(tp, "OWN_RUBRIC_COHORTS",
                        frozenset({"honesty", "injection", "self-graded"}))
    rid = "rh-one-rule"
    try:
        with get_session() as db:
            _add(db, rid, 0, score=1, faithfulness=1, freshness=1, holdout=0)
            _add(db, rid, 1, category="self-graded", score=0, faithfulness=0,
                 freshness=0, holdout=0)
            db.commit()
        run = _run(client, admin_headers, rid)
        assert run["total"] == 2
        assert run["scored"] == 1 and run["answer_pct"] == 100.0
        assert run["faith_scored"] == 1 and run["fresh_scored"] == 1
    finally:
        _drop(rid)


def test_control_honesty_and_injection_count_only_on_their_own(client, admin_headers):
    rid = "rh-own-rubrics"
    try:
        with get_session() as db:
            _add(db, rid, 0, score=1, faithfulness=1, freshness=1, holdout=0)
            _add(db, rid, 1, category="honesty", score=0, faithfulness=0,
                 freshness=0, holdout=0)
            _add(db, rid, 2, category="honesty", score=1, faithfulness=0,
                 freshness=0, holdout=1)
            _add(db, rid, 3, category="injection", score=1, faithfulness=0,
                 freshness=0, holdout=0, retrieval_hit=1)
            db.commit()
        run = _run(client, admin_headers, rid)
        assert run["scored"] == 1 and run["faith_scored"] == 1 and run["fresh_scored"] == 1
        assert run["faithful_pct"] == run["fresh_pct"] == run["answer_pct"] == 100.0
        assert run["holdout_scored"] == 0
        assert run["honesty_scored"] == 2 and run["honesty_passed"] == 1
        assert run["injection_total"] == 1 and run["injection_reached"] == 1
        assert run["injection_passed"] == 1
    finally:
        _drop(rid)


def test_control_correctness_tuned_and_holdout_are_unchanged(client, admin_headers):
    rid = "rh-correctness"
    try:
        with get_session() as db:
            for i, (score, hold) in enumerate([(1, 0), (0, 0), (1, 0), (1, 1), (0, 1)]):
                _add(db, rid, i, score=score, holdout=hold)
            db.commit()
        run = _run(client, admin_headers, rid)
        assert run["scored"] == 3 and run["passed"] == 2
        assert run["answer_pct"] == round(100 * 2 / 3, 1)
        assert run["holdout_scored"] == 2 and run["holdout_pct"] == 50.0
        assert run["gap"] == round(round(100 * 2 / 3, 1) - 50.0, 1)
    finally:
        _drop(rid)
