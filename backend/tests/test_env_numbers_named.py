"""Every numeric setting is read through az_core.env_num (2026-11-30, az_core
1.5.0, the fleet desk's Stage 4).

A bare int(os.getenv("NAME", "default")) refuses a bad value with Python's own
ValueError: it never names the variable, and it quotes the value, which can be
a secret on the wrong line of an env file, into the boot log. env_int and
env_float refuse with the variable's name and its default and never the value.

FIX:
  - no module under app/ casts an environment read to a number bare: int() or
    float() around os.getenv(...), os.environ.get(...) or os.environ[...]
  - a numeric setting this backend reads at import refuses a bad value by
    name, without the value (the package's own tests hold the rest)
CONTROL:
  - the scan finds a bare parse in a planted source, in each of its forms, and
    passes the env_int form
"""
import ast
import pathlib

import pytest

APP = pathlib.Path(__file__).resolve().parents[1] / "app"


def _env_read(node) -> bool:
    if isinstance(node, ast.Subscript):
        v = node.value
        return (isinstance(v, ast.Attribute) and v.attr == "environ"
                and isinstance(v.value, ast.Name) and v.value.id == "os")
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    f = node.func
    if f.attr == "getenv" and isinstance(f.value, ast.Name) and f.value.id == "os":
        return True
    return (f.attr == "get" and isinstance(f.value, ast.Attribute) and f.value.attr == "environ"
            and isinstance(f.value.value, ast.Name) and f.value.value.id == "os")


def bare_parses(source: str) -> list[int]:
    """The lines where int() or float() is called on an environment read."""
    return sorted(n.lineno for n in ast.walk(ast.parse(source))
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                  and n.func.id in ("int", "float") and n.args and _env_read(n.args[0]))


def test_no_module_under_app_parses_a_numeric_setting_bare():
    found = []
    for path in sorted(APP.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        for line in bare_parses(path.read_text(encoding="utf-8-sig")):
            found.append("%s:%d" % (path.relative_to(APP).as_posix(), line))
    assert found == [], "read these through az_core.env_num.env_int / env_float: %s" % found


def test_a_bad_value_at_import_refuses_by_name_without_the_value(monkeypatch):
    from az_core.env_num import env_int
    monkeypatch.setenv("RATE_LIMIT_REQUESTS", "pw-on-the-wrong-line")
    with pytest.raises(ValueError) as exc:
        env_int("RATE_LIMIT_REQUESTS", "20")
    assert "RATE_LIMIT_REQUESTS" in str(exc.value)
    assert "pw-on-the-wrong-line" not in str(exc.value)
    assert exc.value.__cause__ is None and exc.value.__suppress_context__


def test_control_the_scan_finds_each_bare_form_and_passes_the_named_one():
    planted = ("import os\n"
               "A = int(os.getenv('A', '1'))\n"
               "B = float(os.environ.get('B', '0.5'))\n"
               "C = int(os.environ['C'])\n"
               "from az_core.env_num import env_int\n"
               "D = env_int('D', '1')\n"
               "E = int(float(os.getenv('E', '1')) * 2)\n")
    assert bare_parses(planted) == [2, 3, 4, 7]
