"""az_core.totp: the one check of an authenticator code's time step, and the
clock it reads (2026-11-30, az_core 1.4.0).

FIX (each fails where the module is missing):
  - matched_step names the step a code is right for: the current one, the one
    before or the one after, and None for a wrong code or one two steps away
  - it reads the time through now(), so a pinned now() decides the step: a
    code made at a pinned moment matches that moment's step, even in the last
    tenth of a second before the step changes (the edge the backends' tests
    fell on)
  - the step is the UTC epoch's: the same value pyotp gives a zone-aware UTC
    time, never a local wall-clock reading
  - it imports nothing at module level but the standard library (pyotp is
    the backend's, read inside the call)
CONTROL:
  - unpinned, now() is time.time()
"""
import ast
import datetime
import pathlib
import time

import pyotp
import pytest

from az_core import totp

SEED = pyotp.random_base32()


@pytest.fixture
def at(monkeypatch):
    """Pin totp.now() to `t` and return the code pyotp makes for `t` plus
    `offset` steps."""
    def pin(t, offset=0):
        monkeypatch.setattr(totp, "now", lambda: t)
        return pyotp.TOTP(SEED).at(t, offset)
    return pin


def test_the_current_step_and_its_two_neighbours_match_and_nothing_else(at):
    t = 1_800_000_015.0
    step = int(t // 30)
    for offset in (-1, 0, 1):
        assert totp.matched_step(SEED, at(t, offset)) == step + offset
    assert totp.matched_step(SEED, pyotp.TOTP(SEED).at(t, 2)) is None
    assert totp.matched_step(SEED, pyotp.TOTP(SEED).at(t, -2)) is None
    wrong = next(c for c in ("000000", "111111", "222222", "333333")
                 if c not in {pyotp.TOTP(SEED).at(t, o) for o in (-1, 0, 1)})
    assert totp.matched_step(SEED, wrong) is None


def test_a_pinned_moment_decides_the_step_even_at_its_edge(at):
    edge = 1_800_000_029.95          # the last twentieth of a second of a step
    assert totp.matched_step(SEED, at(edge)) == int(edge // 30)
    after = edge + 0.1               # the next step
    assert totp.matched_step(SEED, at(after)) == int(after // 30)
    assert int(after // 30) == int(edge // 30) + 1


def test_the_step_is_the_utc_epochs_never_the_local_clocks(at):
    t = 1_800_000_015.0
    code = at(t)
    expected = pyotp.TOTP(SEED).timecode(
        datetime.datetime.fromtimestamp(t, datetime.timezone.utc))
    assert expected == int(t // 30)
    assert totp.matched_step(SEED, code) == expected


def test_it_imports_only_the_standard_library_at_module_level():
    tree = ast.parse(pathlib.Path(totp.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add((node.module or "").split(".")[0])
    assert names <= {"datetime", "time"}, names


def test_control_unpinned_now_is_the_wall_clock():
    before = time.time()
    got = totp.now()
    assert before <= got <= time.time()
