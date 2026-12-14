"""vector_store.FILTER_KEY_MAX: the longest key a filter may name, as a name (since 1.8.3).

A backend that builds keys from outside names cut them to a 64 it had copied
out of the store's private pattern. The limit is unchanged (decided
2026-12-13); it is exported, and the pattern and the refusal's words are
built from it, so the three cannot disagree. No database needed.
"""
import pytest

from az_core import vector_store as vs


def test_the_limit_is_sixty_four():
    assert vs.FILTER_KEY_MAX == 64


def test_a_key_at_the_limit_is_taken_and_one_past_it_refused():
    vs._check_filter_key("a" * vs.FILTER_KEY_MAX)
    with pytest.raises(ValueError):
        vs._check_filter_key("a" * (vs.FILTER_KEY_MAX + 1))


def test_the_refusal_names_the_limit():
    with pytest.raises(ValueError, match=f"at most {vs.FILTER_KEY_MAX}"):
        vs._check_filter_key("a" * (vs.FILTER_KEY_MAX + 1))


def test_the_rest_of_the_rule_is_as_it_was():
    for good in ("source", "from_file", "acl_g_sales_team_1a2b3c", "a.b-c", "_x"):
        vs._check_filter_key(good)
    for bad in ("$and", "1st", "", "a b", "a/b", None, 5):
        with pytest.raises(ValueError):
            vs._check_filter_key(bad)
