"""Every advisory accepted for the extractor keeps its reason true (2026-12-31).

The daily dependency scan reads the extractor's packages against each project's
own advisories and fails on a pin in a published range, unless
extractor/repo-advisories-accepted.txt accepts it with a reason. This box exists
to hold a hostile file, so an advisory that costs memory or time may be accepted
on the box's limits - while those limits, and the tests that prove them on
Linux, are still there.

FIX:
  - every accepted advisory has a reason and a guard here
  - pypdf's large decoded streams (GHSA-rvrg-hgq3-7xhv, fixed in 7.5.0, not on
    PyPI that day): server.py caps each parse's address space at 512 MB or less,
    and the tests that run a memory-eating parse and a decompression bomb against
    that cap are in test_server.py
CONTROL:
  - the guard fails on a server with no cap, a higher cap, or a missing test
"""
import ast
import pathlib
import re

BOX = pathlib.Path(__file__).resolve().parents[1]
ACCEPTED = BOX / "repo-advisories-accepted.txt"
CAP_MB = 512
CONTAINMENT = {"test_a_parse_that_eats_memory_is_stopped_at_the_cap",
               "test_a_decompression_bomb_is_contained",
               "test_a_spinning_parse_is_killed_at_the_clock"}


def _memory_held(server_src: str, tests_src: str) -> list[str]:
    """What is missing from the memory containment; empty when it holds."""
    missing = []
    caps = re.findall(r"^MEMORY_BYTES = (\d+) \* 1024 \* 1024$", server_src, re.M)
    if len(caps) != 1 or not 0 < int(caps[0]) <= CAP_MB:
        missing.append("MEMORY_BYTES of 512 MB or less")
    if not any(isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "setrlimit"
               and ast.unparse(n) == "resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))"
               for n in ast.walk(ast.parse(server_src))):
        missing.append("RLIMIT_AS set to MEMORY_BYTES")
    there = {n.name for n in ast.parse(tests_src).body if isinstance(n, ast.FunctionDef)}
    return missing + sorted(CONTAINMENT - there)


GUARDS = {"GHSA-rvrg-hgq3-7xhv": _memory_held}


def _sources() -> tuple[str, str]:
    return ((BOX / "server.py").read_text(encoding="utf-8"),
            (BOX / "tests" / "test_server.py").read_text(encoding="utf-8"))


def test_every_accepted_advisory_has_a_reason_and_a_guard_that_holds():
    lines = [line.strip() for line in ACCEPTED.read_text(encoding="utf-8").splitlines()]
    accepted = dict(line.partition("=")[::2] for line in lines if line and not line.startswith("#"))
    assert accepted, "the acceptance file holds none: delete it, its flag in ci.yml and this test"
    for ghsa, reason in accepted.items():
        assert re.fullmatch(r"GHSA(-[0-9a-z]{4}){3}", ghsa), ghsa
        assert reason.strip(), "%s is accepted without a reason" % ghsa
        assert ghsa in GUARDS, "%s is accepted with no guard in this file" % ghsa
        assert GUARDS[ghsa](*_sources()) == [], "%s's reason no longer holds" % ghsa


def test_control_the_guard_sees_a_lost_cap_and_a_lost_test():
    server, tests = _sources()
    assert _memory_held(server.replace("MEMORY_BYTES = 512 *", "MEMORY_BYTES = 4096 *"), tests) == [
        "MEMORY_BYTES of 512 MB or less"]
    assert _memory_held(server.replace("resource.setrlimit(resource.RLIMIT_AS,", "print(resource.RLIMIT_AS,"), tests) == [
        "RLIMIT_AS set to MEMORY_BYTES"]
    assert _memory_held(server, tests.replace("def test_a_decompression_bomb_is_contained", "def off")) == [
        "test_a_decompression_bomb_is_contained"]
