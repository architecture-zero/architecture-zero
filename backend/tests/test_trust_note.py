"""The trust panel's note (2026-12-12): an operator's one line on the public page.

First use: a dated line that an instance's search stack changed under its
numbers. The panel derives every number from stored eval rows; the note is
the one thing on it an admin writes by hand, so it has its own key, a cap on
write and on read, and it never moves the run-setup stamp (a sentence on a
page is not a setting any answer reads, so writing one must not end a band).

Before this change the admin write refused the key as unknown and the panel
carried no `note`; the tests below fail there and pass here.
"""
import app.trust_panel as tp
from app.config import get_config, set_config
from app.run_setup import run_setup_stamp

_KEY = tp.TRUST_NOTE_KEY
_TEXT = ("Dec 12, 2026: this instance moved to a new search stack (Postgres with "
         "pgvector and a new embedder). Measured against the Oct 23 run, answer "
         "quality did not change.")


def _restore(before):
    set_config(_KEY, before or "")
    tp.clear_trust_cache()


def test_no_note_by_default(client):
    before = get_config(_KEY, None)
    try:
        set_config(_KEY, "")
        tp.clear_trust_cache()
        body = client.get("/api/trust").json()
        assert "note" in body
        assert body["note"] is None
    finally:
        _restore(before)


def test_an_admin_sets_the_note_and_the_public_page_shows_it(client, admin_headers):
    before = get_config(_KEY, None)
    try:
        r = client.patch("/api/admin/config", headers=admin_headers, json={_KEY: _TEXT})
        assert r.status_code == 200, r.text
        # The write clears the panel's one-minute cache, so the very next
        # public load carries it - no headers: the page is public by design.
        assert client.get("/api/trust").json()["note"] == _TEXT
    finally:
        _restore(before)


def test_a_long_note_is_refused_whole(client, admin_headers):
    before = get_config(_KEY, None)
    thr_before = get_config("rag_similarity_threshold", None)
    try:
        r = client.patch("/api/admin/config", headers=admin_headers,
                         json={_KEY: "x" * (tp.TRUST_NOTE_MAX_CHARS + 1),
                               "rag_similarity_threshold": 0.33})
        assert r.status_code == 400, r.text
        assert _KEY in r.json()["detail"]
        # Refused before the first write: the other key in the body is untouched.
        assert get_config("rag_similarity_threshold", None) == thr_before
        assert get_config(_KEY, None) == before
    finally:
        _restore(before)


def test_a_row_written_around_the_endpoint_is_capped_on_read(client):
    before = get_config(_KEY, None)
    try:
        set_config(_KEY, "y" * 1000)
        tp.clear_trust_cache()
        assert len(client.get("/api/trust").json()["note"]) == tp.TRUST_NOTE_MAX_CHARS
    finally:
        _restore(before)


def test_the_note_never_moves_the_run_setup_stamp(client):
    before = get_config(_KEY, None)
    opts = {"writer": "w", "use_rag": True, "n_results": 5}
    try:
        set_config(_KEY, "")
        s1 = run_setup_stamp(opts)
        set_config(_KEY, _TEXT)
        assert run_setup_stamp(opts) == s1
    finally:
        _restore(before)


def test_a_real_setting_still_moves_the_stamp(client):
    """The control: the exclusion is the note's alone."""
    before = get_config("rag_similarity_threshold", None)
    opts = {"writer": "w", "use_rag": True, "n_results": 5}
    try:
        set_config("rag_similarity_threshold", "0.40")
        s1 = run_setup_stamp(opts)
        set_config("rag_similarity_threshold", "0.55")
        assert run_setup_stamp(opts) != s1
    finally:
        if before is None:
            set_config("rag_similarity_threshold", "0.40")
        else:
            set_config("rag_similarity_threshold", before)


def test_the_admin_allowlist_names_the_note_key():
    """The allowlist holds literals (the 500-sweep test reads them as strings),
    so the key is spelled out there; this keeps the two spellings one."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "app/routers/admin.py").read_text(encoding="utf-8")
    assert f'"{tp.TRUST_NOTE_KEY}"' in src
