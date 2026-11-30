"""az_core.env_num: the one parser for a numeric setting (2026-11-30, az_core
1.5.0).

FIX (each fails where the module is missing):
  - a value that is not a number refuses, and the error names the variable and
    its default, never the value, with nothing chained beneath it (Python's
    own error quotes the value, and a value on the wrong line of an env file
    can be a secret)
  - a blank value takes the default, where the bare parse failed on it
  - a default given as a number is read the same as one given as text
CONTROL:
  - a good value parses, whitespace around it allowed, as int() and float()
    read it; an unset variable takes the default
  - env_int and env_float are env_num with int and float
"""
import pytest

from az_core.env_num import env_float, env_int, env_num

NAME = "AZ_CORE_TEST_NUMBER"
SECRET = "sk-not-a-number-9f2c"


def test_a_bad_value_refuses_naming_the_variable_and_default_never_the_value(monkeypatch):
    monkeypatch.setenv(NAME, SECRET)
    for parse, default in ((env_int, "20"), (env_float, "0.40")):
        with pytest.raises(ValueError) as exc:
            parse(NAME, default)
        msg = str(exc.value)
        assert NAME in msg and default in msg, msg
        assert SECRET not in msg, msg
        assert exc.value.__cause__ is None and exc.value.__suppress_context__


def test_a_float_is_not_an_int(monkeypatch):
    monkeypatch.setenv(NAME, "2.5")
    with pytest.raises(ValueError, match="not a valid int"):
        env_int(NAME, "1")
    assert env_float(NAME, "1") == 2.5


def test_a_blank_value_takes_the_default(monkeypatch):
    monkeypatch.setenv(NAME, "   ")
    assert env_int(NAME, "7") == 7
    with pytest.raises(ValueError):
        int("   ")                      # what the bare parse did with it


def test_a_numeric_default_reads_as_a_text_one(monkeypatch):
    monkeypatch.delenv(NAME, raising=False)
    assert env_int(NAME, 1024 * 1024) == env_int(NAME, str(1024 * 1024)) == 1048576
    assert env_float(NAME, 0.4) == env_float(NAME, "0.4") == 0.4


def test_control_good_values_and_unset(monkeypatch):
    monkeypatch.setenv(NAME, " 1234 ")
    assert env_int(NAME, "6000") == 1234 == int(" 1234 ")
    monkeypatch.setenv(NAME, "1_000")
    assert env_int(NAME, "6000") == 1000 == int("1_000")
    monkeypatch.setenv(NAME, "1e3")
    assert env_float(NAME, "0") == 1000.0
    monkeypatch.delenv(NAME)
    assert env_int(NAME, "6000") == 6000
    assert env_float(NAME, "0.40") == 0.40


def test_control_the_two_are_env_num_with_int_and_float(monkeypatch):
    monkeypatch.setenv(NAME, "42")
    assert env_int(NAME, "0") == env_num(NAME, "0", int)
    assert env_float(NAME, "0") == env_num(NAME, "0", float)
