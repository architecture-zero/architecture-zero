"""This repository's own files, read by az_core.scanned_images, and the weekly
image scan they feed (2026-11-17; split out 2026-11-29).

The lister and its rules are the az_core package's (az_core.scanned_images,
tested there on throwaway trees since az_core 1.1.0). What stays here is what
only this repository can answer: its own compose files and Dockerfiles list
clean, no service in its default compose file runs a base by its tag, and its
own image-scan workflow is wired the way the scan needs. One text on every
surface that carries it.

GUARD:
  - this repository's own files list clean: at least one entry, each image
    tagged, each build's Dockerfile there
  - no service in the default compose file runs a Dockerfile base by its tag
FIX (each fails where the workflow is missing or rewired):
  - weekly and on demand only; contents: read and nothing more, no token
    left by a checkout; the listing from the installed az_core pin; a matrix
    over the listing with fail-fast off; a build entry built from a fresh base
    and its image the one scanned; the repository scan's trivy pin, version
    and runner in image mode with the same flags
"""
from pathlib import Path

import pytest
import yaml

from az_core import scanned_images

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "image-scan.yml"
TRIVY_ACTION = "aquasecurity/trivy-action@"


@pytest.fixture(scope="module")
def lsi():
    return scanned_images


# --- this repository --------------------------------------------------------


def test_guard_this_repository_lists_clean(lsi):
    """GUARD: what the weekly run's first job will print, read here first: no
    error, at least one entry, every image tagged or pinned by digest, every
    build's Dockerfile there."""
    entries = lsi.list_entries(str(REPO))
    assert entries
    for entry in entries:
        if "image" in entry:
            img = entry["image"]
            assert "@" in img or ":" in img.rsplit("/", 1)[-1], img
        else:
            assert (REPO / entry["dockerfile"]).is_file(), entry
            assert (REPO / entry["context"]).is_dir(), entry


def test_guard_no_compose_service_runs_a_base_by_its_tag(lsi):
    """GUARD: a build host may pull every Dockerfile base by name before it
    builds (--bases). A service in the compose file a bare `docker compose`
    runs there, running one of those tags as its own image, would then be
    recreated at its next `compose up -d` whenever the tag moved, dropping its
    open connections unplanned. A service image that is also a base is pinned
    to its exact version instead. Other compose files (a client deployment's,
    named with -f) run on hosts that pull their own way."""
    default = [p for p in lsi.compose_files(str(REPO))
               if Path(p).name in ("docker-compose.yml", "docker-compose.yaml",
                                   "compose.yml", "compose.yaml")]
    bases = set(lsi.list_bases(str(REPO)))
    images, _builds = lsi.read_compose(str(REPO), default)
    assert not bases & set(images), sorted(bases & set(images))


# --- the workflow -----------------------------------------------------------


def _workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _trivy_steps(job):
    return [s for s in job.get("steps") or [] if str(s.get("uses", "")).startswith(TRIVY_ACTION)]


def test_the_workflow_runs_weekly_and_on_demand_only():
    """FIX: never on push or pull request - an image's findings move with the
    vulnerability database, not with this tree, and minutes cost money."""
    wf = _workflow()
    on = wf.get("on", wf.get(True))   # YAML 1.1 reads a bare `on` key as true
    assert set(on) == {"schedule", "workflow_dispatch"}
    (entry,) = on["schedule"]
    minute, _hour, day_of_month, month, day_of_week = entry["cron"].split()
    assert minute.isdigit() and minute not in ("0", "00")   # off the top of the hour
    assert day_of_month == "*" and month == "*" and day_of_week.isdigit()


def test_the_workflow_reads_nothing_but_contents():
    """FIX: contents: read for the whole file, no job asks for more, and no
    checkout leaves the token in .git/config for the steps after it."""
    wf = _workflow()
    assert wf["permissions"] == {"contents": "read"}
    for name, job in wf["jobs"].items():
        assert "permissions" not in job, name
        checkouts = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")]
        assert checkouts, name
        for step in checkouts:
            assert (step.get("with") or {}).get("persist-credentials") is False, name


def test_the_scan_is_a_matrix_over_the_listing():
    """FIX: the first job prints the list, read by the az_core this repository
    pins (installed by hash, no other copy of the lister), the scan runs once
    per entry, and one image's finding does not cancel the others."""
    jobs = _workflow()["jobs"]
    listing, scan = jobs["list"], jobs["scan"]
    runs = "\n".join(s.get("run", "") for s in listing["steps"])
    assert "--no-deps --require-hashes -r backend/requirements-core.txt" in runs
    assert "python -m az_core.scanned_images --root . --json" in runs
    assert "list_scanned_images" not in runs
    assert listing["outputs"]["entries"] == "${{ steps.list.outputs.entries }}"
    assert scan["needs"] == "list"
    assert scan["strategy"]["fail-fast"] is False
    assert scan["strategy"]["matrix"]["entry"] == "${{ fromJSON(needs.list.outputs.entries) }}"


def test_a_build_entry_is_built_and_its_image_is_the_one_scanned():
    """FIX: a build entry (and only a build entry) is built after the
    checkout, from a freshly pulled base, with its context, Dockerfile and
    target handed over as environment variables; the scan reads the tag that
    build wrote, and a pull entry's own image otherwise."""
    scan = _workflow()["jobs"]["scan"]
    steps = scan["steps"]
    builds = [s for s in steps if "docker build" in s.get("run", "")]
    (build,) = builds
    assert steps.index(build) > 0 and steps[0]["uses"].startswith("actions/checkout@")
    assert build["if"] == "${{ matrix.entry.dockerfile }}"
    assert build["env"] == {
        "BUILD_CONTEXT": "${{ matrix.entry.context }}",
        "BUILD_DOCKERFILE": "${{ matrix.entry.dockerfile }}",
        "BUILD_TARGET": "${{ matrix.entry.target }}",
    }
    run = build["run"]
    assert "--pull" in run
    assert '-f "$BUILD_DOCKERFILE"' in run and '"$BUILD_CONTEXT"' in run and "$BUILD_TARGET" in run
    tag = run.split(" -t ", 1)[1].split()[0]
    (trivy,) = _trivy_steps(scan)
    assert steps.index(trivy) > steps.index(build)
    assert trivy["with"]["image-ref"] == "${{ matrix.entry.image || '%s' }}" % tag


def test_the_scan_uses_the_repository_scans_trivy_pin_in_image_mode():
    """FIX: the same action pin, scanner version and runner as the repository
    scan in this repository's other workflows, so a bump to one is a visible
    mismatch here; image mode, HIGH and CRITICAL, fixed findings only, a
    finding fails the job. The checkout comes first, for .trivyignore."""
    theirs = []
    for path in sorted(WORKFLOW.parent.glob("*.y*ml")):
        if path.name == WORKFLOW.name:
            continue
        for job in (yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs") or {}).values():
            theirs.extend((job, step) for step in _trivy_steps(job))
    assert theirs, "no repository trivy job to take the pin from"
    pins = {step["uses"] for _, step in theirs}
    versions = {step["with"]["version"] for _, step in theirs}
    runners = {str(job["runs-on"]) for job, _ in theirs}
    assert len(pins) == len(versions) == len(runners) == 1, (pins, versions, runners)

    jobs = _workflow()["jobs"]
    scan = jobs["scan"]
    (mine,) = _trivy_steps(scan)
    assert mine["uses"] == pins.pop()
    assert mine["with"]["version"] == versions.pop()
    runner = runners.pop()
    assert str(scan["runs-on"]) == runner and str(jobs["list"]["runs-on"]) == runner
    assert scan["steps"][0]["uses"].startswith("actions/checkout@")
    w = mine["with"]
    assert w["scan-type"] == "image"
    assert w["image-ref"].startswith("${{ matrix.entry.image")
    assert w["severity"] == "HIGH,CRITICAL"
    assert w["ignore-unfixed"] is True
    assert str(w["exit-code"]) == "1"


def test_no_expression_reaches_a_shell():
    """FIX: a name read from a file reaches the scan as an action input, never
    pasted into a run: script, where a quote in it would be shell."""
    for name, job in _workflow()["jobs"].items():
        for step in job["steps"]:
            assert "${{" not in step.get("run", ""), (name, step.get("name"))
