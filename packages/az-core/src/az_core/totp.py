"""The one check of an authenticator code's time step, and the clock it reads.

Every door that takes a code (the sign-in's second step, the code step-up,
the unlock of the caller's own account, the enrollment confirm) asks its
surface's security.totp_code_refusal, and that asks matched_step here: is
the code right for the step before, the current one or the next, and for
which. The same function ran on every surface as security._matched_step
until az_core 1.4.0 (2026-11-30).

now() is the clock it reads, and the only one. A test that makes a code and
then sends it pins now() to one moment, so the code it made and the check
that reads it share that moment, and no 30-second step's edge can fall
between them. Before, a test took its code from time.time() and the check
read the clock again a moment later; under a loaded whole-suite run the step
moved in between, and a test comparing recorded steps failed (on all five
surfaces, at every whole run on one machine in a night).

The step is computed from a zone-aware UTC time. The function it replaces
passed a naive local time, which pyotp turns into seconds through mktime: in
the hour a daylight-saving zone repeats, that can read an hour off. The
backends run in UTC, where the two agree.

pyotp is the backend's (each surface pins its version); the package declares
no dependencies (pyproject.toml says why).
"""
import datetime
import time


def now() -> float:
    """The time a code is checked at: time.time(), read through this one name
    so a test can pin it."""
    return time.time()


def matched_step(seed: str, code: str) -> int | None:
    """The time step `code` is right for under `seed` - the current one, the
    one before or the one after - or None. All three are compared, each in
    constant time, whichever one matches."""
    import pyotp  # function-local, as the backends import it
    totp = pyotp.TOTP(seed)
    current = totp.timecode(datetime.datetime.fromtimestamp(now(), datetime.timezone.utc))
    matched = None
    for offset in (-1, 0, 1):
        if pyotp.utils.strings_equal(code, totp.generate_otp(current + offset)):
            matched = current + offset
    return matched
