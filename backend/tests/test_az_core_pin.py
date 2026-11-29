"""This backend runs the az_core it pins, and meets its host contract (2026-11-29).

The nine shared modules (turn_guard, body_limit, closing_stream, self_check,
boot_history, model_catalog, pii, access_log, restore_flag) come from the
az_core package, pinned by one line in requirements-core.txt: the release's
wheel and that wheel's sha256. main.py runs host_contract.check() at boot;
these hold the same facts in the suite, so a pin, a contract or a copy that
drifts fails here first.
"""

import pathlib
import re

import az_core
from az_core import host_contract

BACKEND = pathlib.Path(__file__).resolve().parents[1]
PIN = BACKEND / "requirements-core.txt"
LINE = re.compile(
    r"^az-core @ https://github\.com/architecture-zero/architecture-zero/releases/download/"
    r"az-core-v(?P<tag>\d+\.\d+\.\d+)/az_core-(?P<ver>\d+\.\d+\.\d+)-py3-none-any\.whl"
    r" --hash=sha256:[0-9a-f]{64}$")


def _pin():
    lines = [l.strip() for l in PIN.read_text(encoding="utf-8").splitlines()
             if l.strip() and not l.strip().startswith("#")]
    assert len(lines) == 1, f"requirements-core.txt holds one requirement, found {lines}"
    m = LINE.match(lines[0])
    assert m, f"not a release wheel pinned by its sha256: {lines[0]}"
    assert m["tag"] == m["ver"], lines[0]
    return m["ver"]


def test_this_backend_meets_az_cores_host_contract():
    assert host_contract.missing() == []


def test_the_pin_is_one_release_wheel_with_its_hash():
    _pin()


def test_the_installed_az_core_is_the_pinned_one():
    """Where az_core is installed from the pin, it is the pinned version. The
    repository that holds az_core's source tests that source instead (an
    editable install inside this checkout), which may be ahead of its pin."""
    source = pathlib.Path(az_core.__file__).resolve()
    if BACKEND.parent in source.parents:
        return
    assert az_core.__version__ == _pin()


def test_no_packaged_module_is_carried_as_a_copy():
    own = sorted((BACKEND / "app").glob("*.py"))
    packaged = {p.stem for p in pathlib.Path(az_core.__file__).parent.glob("*.py")} - {
        "__init__", "host_contract"}
    copies = sorted(p.name for p in own if p.stem in packaged)
    assert not copies, f"app/ carries packaged modules again: {copies}"
