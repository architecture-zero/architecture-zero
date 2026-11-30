"""az_core.clock.utcnow: the deprecated datetime.utcnow()'s value, from a call
that is not deprecated (2026-11-30, az_core 1.3.0).

FIX (each fails where the module is missing):
  - it returns a naive datetime: no zone, so it compares with the naive times
    already stored and writes the same ISO text they hold (no "+00:00")
  - its value is UTC now, the same instant datetime.now(timezone.utc) reads
  - calling it raises no warning at all (warnings as errors), where
    datetime.utcnow() raises a DeprecationWarning on Python 3.12 and later
  - it imports nothing but the standard library's datetime
CONTROL (true with or without the module):
  - datetime.utcnow() itself is deprecated here, the reason for the module,
    on a Python that deprecates it
"""
import ast
import pathlib
import sys
import warnings
from datetime import datetime, timedelta, timezone

import pytest

from az_core import clock


def test_it_is_naive_and_compares_with_a_stored_naive_time():
    now = clock.utcnow()
    assert now.tzinfo is None
    stored = datetime(2026, 1, 1, 12, 0, 0)          # how a DateTime column with no zone reads back
    assert now > stored
    assert "+" not in now.isoformat() and not now.isoformat().endswith("Z")


def test_it_is_utc_now():
    before = datetime.now(timezone.utc).replace(tzinfo=None)
    got = clock.utcnow()
    after = datetime.now(timezone.utc).replace(tzinfo=None)
    assert before <= got <= after
    assert abs(got - before) < timedelta(seconds=5)


def test_it_raises_no_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        clock.utcnow()


def test_it_imports_only_datetime():
    tree = ast.parse(pathlib.Path(clock.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported == {"datetime"}


@pytest.mark.skipif(sys.version_info < (3, 12), reason="datetime.utcnow() is deprecated from Python 3.12")
def test_control_the_old_call_is_deprecated_here():
    with pytest.warns(DeprecationWarning):
        datetime.utcnow()
