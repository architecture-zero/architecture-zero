"""The Python the core runs on (2026-12-01): 3.13, from 3.11.

Every image here that runs Python builds on one base, pinned by its digest,
as vectordb/Dockerfile pins its own: a tag alone moves under a build, and a
digest names the bytes a build was read and scanned on. CI's Python is that
base's, so the suite, the scans and the release resolve the pins the images
run. The package keeps a floor below it, tested on its own.

FIX (each fails on the tree before the change: python:3.11-slim by its tag,
and CI on 3.11 alone):
  - every Dockerfile here that builds on Python names the same base, and that
    base is python:3.13.<patch>-slim-trixie pinned by digest
  - every setup-python step in every workflow runs the base's minor version,
    and any other version a step installs is az_core's requires-python floor
  - CI's package job runs the package's tests on the floor it declares, so a
    surface still on that floor can take a release
GUARD (true before and after; fails the day the two part):
  - check_extractor.sh runs the client in that same base by default: the
    backend's client, in the backend's Python
"""
import re
import tomllib
from pathlib import Path

import pytest
import yaml

from az_core import scanned_images

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"
CHECK_EXTRACTOR = REPO / "backend" / "scripts" / "check_extractor.sh"
PYPROJECT = REPO / "packages" / "az-core" / "pyproject.toml"
PYTHON_DOCKERFILES = ("backend/Dockerfile", "extractor/Dockerfile")
BASE = re.compile(r"^python:(3\.13)\.\d+-slim-trixie@sha256:[0-9a-f]{64}$")

pytestmark = pytest.mark.skipif(not WORKFLOWS.is_dir(),
                                reason="the workflows are not in this checkout")


def _base() -> str:
    """The one Python base every Python image here builds on."""
    bases = {b for b in scanned_images.list_bases(str(REPO)) if b.startswith("python:")}
    assert len(bases) == 1, sorted(bases)
    (base,) = bases
    return base


def _setup_python_versions() -> list[tuple[str, list[list[str]]]]:
    """(where, the versions each setup-python step installs, in order) for
    every job that sets one up."""
    found = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        jobs = yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs") or {}
        for name, job in jobs.items():
            steps = [str((s.get("with") or {}).get("python-version", "")).split()
                     for s in job.get("steps") or []
                     if str(s.get("uses", "")).startswith("actions/setup-python@")]
            if steps:
                found.append(("%s %s" % (path.name, name), steps))
    return found


def _floor() -> str:
    spec = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["requires-python"]
    m = re.fullmatch(r">=(3\.\d+)", spec)
    assert m, spec
    return m.group(1)


def test_every_python_image_builds_on_one_base_pinned_by_digest():
    base = _base()
    assert BASE.match(base), base
    for rel in PYTHON_DOCKERFILES:
        text = (REPO / rel).read_text(encoding="utf-8")
        assert re.findall(r"^FROM\s+(\S+)", text, re.M) == [base], rel


def test_ci_runs_the_bases_python_and_nothing_else_but_the_floor():
    """Each job's last setup-python is the base's minor version, so it is the
    job's `python`; a step before it may only set up the package's floor."""
    match = BASE.match(_base())
    assert match, _base()
    jobs = _setup_python_versions()
    assert jobs
    for where, steps in jobs:
        assert steps[-1] == [match.group(1)], (where, steps)
        assert all(v == [_floor()] for v in steps[:-1]), (where, steps)


def test_the_extractor_check_runs_the_client_in_the_same_base():
    text = CHECK_EXTRACTOR.read_text(encoding="utf-8")
    defaults = re.findall(r"\$\{CHECK_EXTRACTOR_CLIENT_IMAGE:-([^}]+)\}", text)
    assert defaults == [_base()], defaults


def test_the_package_job_tests_the_floor_it_declares():
    floor = _floor()
    job = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]["az-core"]
    setups = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/setup-python@")]
    floors = [s for s in setups if str((s.get("with") or {}).get("python-version")) == floor]
    assert len(floors) == 1 and floors[0].get("id"), setups
    path_ref = "${{ steps.%s.outputs.python-path }}" % floors[0]["id"]
    runs = [s for s in job["steps"] if path_ref in (s.get("env") or {}).values()]
    assert len(runs) == 1, "no step runs the floor's python"
    assert "-m pytest packages/az-core/tests" in runs[0]["run"]
