"""The one parser for a numeric setting read from the environment.

Every backend read its numbers as int(os.getenv("NAME", "default")) or the
float form, about sixty to a hundred places per surface, almost all at import.
A bad value already refused to boot, but through Python's own ValueError from
inside an import chain: it never named the variable the operator had just
edited, and it quoted the value, which can be a secret on the wrong line of an
env file, into the boot log. The core's runtime_config carried the fix for its
own seven as _env_num (2026-09-21); since az_core 1.5.0 (2026-11-30) every
surface's every numeric setting reads through here.

Still raises, deliberately: falling back to the default on a bad value would be
the silent-discard shape (the operator sets a value, the instance ignores it,
nothing says so). A misconfigured deployment refuses to boot, and the message
says which variable and what its default is, never the value it could not
use, and chains no error beneath it (the parser's own error quotes the value).

An unset or blank variable takes the default, as before for unset; a blank one
used to fail the parse.
"""
import os


def env_num(name: str, default, cast):
    """`cast` of the environment's `name`, or of `default` when it is unset or
    blank. A value `cast` cannot read raises ValueError naming `name` and the
    default, never the value, with nothing chained beneath it."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        raw = default
    try:
        return cast(raw.strip() if isinstance(raw, str) else raw)
    except (TypeError, ValueError):
        raise ValueError(
            f"{name} is set to a value that is not a valid {cast.__name__}. "
            f"Fix it in .env (the default is {default}) and restart."
        ) from None


def env_int(name: str, default):
    """The environment's `name` as an int, or `default` (env_num says how)."""
    return env_num(name, default, int)


def env_float(name: str, default):
    """The environment's `name` as a float, or `default` (env_num says how)."""
    return env_num(name, default, float)
