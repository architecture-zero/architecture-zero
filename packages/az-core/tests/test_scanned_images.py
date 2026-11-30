"""az_core.scanned_images: what the weekly image scan reads (2026-11-17).

The repository scan reads files and lockfiles. Nothing read the container
images the stack runs: the ones a compose file pulls and the ones it builds.
Each surface's .github/workflows/image-scan.yml scans them, one matrix job per
entry, and the list is read from the files by this module. These pin what the
list holds and what it leaves out and why, on throwaway trees. They were the
first half of every surface's backend/tests/test_list_scanned_images.py until
az_core 1.1.0 (2026-11-29); the second half, the guards on a surface's own
files, stays on each surface as backend/tests/test_image_scan_guards.py.

Since 2026-11-21 a Dockerfile a compose service builds is built by the scan
job and the result scanned, instead of its FROM lines scanned as pulled: a
build stage's base ships nothing, and the OS upgrade a Dockerfile applies on
top of its base was never seen.

FIX (each fails where the module is missing):
  - a compose service's image: is listed; a commented-out service is not
  - a compose service's build: is listed as a build (a path, or a mapping
    with its Dockerfile read against its context and its target stage), once
    however many services share it, and the Dockerfile it builds has its
    bases left out of the pulls
  - every FROM of a Dockerfile no compose service builds is listed: nested,
    suffixed and prefixed file names, a continued line, a --platform flag
    stepped over
  - the same image spelled twice is listed once, an untagged one as :latest
  - an image or a build named through a variable, a name that is not an
    image reference, or a build this checkout cannot reproduce stops the
    listing (exit 2) instead of being dropped from it
  - an empty tree is exit 2, never an empty list
  - --json prints the entries as one line of JSON
  - --root is required: an installed module has no repository to default to
CONTROL (one per skip rule; each fixture holds the thing the rule leaves out
beside a real image, so with the rule removed the wrong name is listed and
the test fails - each was mutation-checked that way when it was written):
  - a stage an earlier FROM named (FROM deps AS builder), any case
  - scratch
  - an image a compose service builds itself, and a service that runs it
  - the bases of a Dockerfile a compose service builds
  - a Dockerfile under node_modules
  - a Dockerfile inside a nested checkout (a git worktree)
"""
import json

import pytest

from az_core import scanned_images


@pytest.fixture(scope="module")
def lsi():
    return scanned_images


def _write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _listed(lsi, root):
    return lsi.list_images(str(root))


# --- what the list holds --------------------------------------------------


def test_a_compose_service_image_is_listed_and_a_commented_one_is_not(lsi, tmp_path):
    """FIX: the image a compose service pulls is listed; a service commented
    out is no service (a line-matching reader would list it)."""
    _write(tmp_path, "docker-compose.yml",
           "services:\n"
           "  db:\n"
           "    image: postgres:16-alpine\n"
           "  # cache:\n"
           "  #   image: memcached:1.6-alpine\n")
    assert _listed(lsi, tmp_path) == ["postgres:16-alpine"]


def test_a_compose_build_is_listed_as_built_and_its_bases_are_not_pulled(lsi, tmp_path):
    """FIX and CONTROL: each build: is one build, its Dockerfile read against
    its context, its target kept; two services building the same thing are
    one build. The bases of a built Dockerfile are not pulls (with that rule
    removed, python:3.11-slim and node:24-alpine are listed); a Dockerfile no
    service builds keeps its bases scanned as pulled."""
    _write(tmp_path, "docker-compose.yml",
           "services:\n"
           "  api:\n"
           "    build: ./api\n"
           "  api-peer:\n"
           "    build:\n"
           "      context: api\n"
           "  web:\n"
           "    build:\n"
           "      context: ./web\n"
           "      dockerfile: Dockerfile.web\n"
           "      target: runtime\n"
           "      args:\n"
           "        GIT_SHA: ${GIT_SHA:-unknown}\n"
           "  worker:\n"
           "    build:\n"
           "      dockerfile: tools/worker.Dockerfile\n")
    _write(tmp_path, "api/Dockerfile", "FROM python:3.11-slim\n")
    _write(tmp_path, "web/Dockerfile.web", "FROM node:24-alpine AS build\nFROM nginx:1.30-alpine AS runtime\n")
    _write(tmp_path, "tools/worker.Dockerfile", "FROM python:3.11-slim\n")
    _write(tmp_path, "other/Dockerfile", "FROM golang:1.23\n")
    assert lsi.list_builds(str(tmp_path)) == [
        (".", "tools/worker.Dockerfile", ""),
        ("api", "api/Dockerfile", ""),
        ("web", "web/Dockerfile.web", "runtime"),
    ]
    assert _listed(lsi, tmp_path) == ["golang:1.23"]


@pytest.mark.parametrize("build, says", [
    ("${APP_DIR}", "through a variable"),
    ("{context: ./api, dockerfile: \"${DOCKERFILE}\"}", "through a variable"),
    ("https://github.com/example/app.git", "remote context"),
    ("{context: ./api, dockerfile_inline: \"FROM alpine:3.20\"}", "dockerfile_inline"),
    ("../elsewhere", "outside the repository"),
    ("{context: ./api, dockerfile: ../../Dockerfile}", "outside the repository"),
    ("./missing", "not a directory"),
    ("{context: ./api, dockerfile: Dockerfile.gone}", "not there"),
    ("{context: ./api, target: \"run time\"}", "not a stage name"),
    ("[./api]", "neither a path nor a mapping"),
], ids=["variable-context", "variable-dockerfile", "remote", "inline", "context-outside",
        "dockerfile-outside", "no-context", "no-dockerfile", "bad-target", "not-a-build"])
def test_a_build_this_checkout_cannot_reproduce_stops_the_listing(lsi, tmp_path, capsys, build, says):
    """FIX: a build the scan job could not run from this checkout, or could
    only run as something other than what compose builds, is exit 2 with the
    reason, never a list without it."""
    _write(tmp_path, "api/Dockerfile", "FROM python:3.11-slim\n")
    _write(tmp_path, "docker-compose.yml",
           "services:\n"
           "  cache:\n"
           "    image: redis:7.4-alpine\n"
           "  app:\n"
           "    build: %s\n" % build)
    with pytest.raises(lsi.ListingError):
        _listed(lsi, tmp_path)
    assert lsi.main(["--root", str(tmp_path), "--json"]) == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.startswith("scanned_images: ") and says in out.err


def test_every_dockerfile_from_is_listed(lsi, tmp_path):
    """FIX: every Dockerfile in the tree no compose service builds, whatever
    its spelling, every FROM in it; a continued line is joined and a
    --platform flag is not an image."""
    _write(tmp_path, "api/Dockerfile", "FROM python:3.11-slim\nRUN true\n")
    _write(tmp_path, "web/Dockerfile.web",
           "# FROM commented:1\nFROM --platform=linux/amd64 node:24-alpine\n")
    _write(tmp_path, "tools/worker.Dockerfile", "FROM \\\n  golang:1.23\n")
    assert _listed(lsi, tmp_path) == ["golang:1.23", "node:24-alpine", "python:3.11-slim"]


def test_the_same_image_spelled_twice_is_listed_once(lsi, tmp_path):
    """FIX: Docker Hub's implied registry and library/ path, and an implied
    :latest, are one image however they are written - and in any file."""
    _write(tmp_path, "docker-compose.yml",
           "services:\n"
           "  edge:\n"
           "    image: nginx:1.30-alpine\n"
           "  cache:\n"
           "    image: docker.io/library/redis\n")
    _write(tmp_path, "docker-compose.extra.yml",
           "services:\n"
           "  cache-two:\n"
           "    image: redis:latest\n")
    _write(tmp_path, "web/Dockerfile", "FROM docker.io/library/nginx:1.30-alpine\n")
    assert _listed(lsi, tmp_path) == ["nginx:1.30-alpine", "redis:latest"]
    # Another registry's library/ path is its own name, and a port is not a tag.
    assert lsi.normalise("ghcr.io/library/tool:1") == "ghcr.io/library/tool:1"
    assert lsi.normalise("localhost:5000/app") == "localhost:5000/app:latest"
    assert lsi.normalise("alpine@sha256:" + "0" * 64) == "alpine@sha256:" + "0" * 64


@pytest.mark.parametrize("rel, text, says", [
    ("Dockerfile", "FROM python:${PY_VERSION}-slim\n", "through a variable"),
    ("docker-compose.yml", "services:\n  db:\n    image: mysql:${MYSQL_TAG:-8.0}\n",
     "through a variable"),
    ("docker-compose.yml", "services:\n  db:\n    image: \"mysql:8.0; echo x\"\n",
     "not an image reference"),
    ("Dockerfile", "FROM\n", "FROM with no image"),
], ids=["arg-in-from", "variable-in-compose", "not-a-reference", "from-without-image"])
def test_a_name_that_cannot_be_listed_truthfully_stops_the_listing(lsi, tmp_path, capsys, rel, text, says):
    """FIX: the listing stops with exit 2, prints nothing to stdout and says
    why on stderr, rather than print every image but the one it could not
    read."""
    _write(tmp_path, "base/Dockerfile", "FROM alpine:3.20\n")   # a real image beside it
    _write(tmp_path, rel, text)
    with pytest.raises(lsi.ListingError):
        _listed(lsi, tmp_path)
    assert lsi.main(["--root", str(tmp_path), "--json"]) == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.startswith("scanned_images: ") and says in out.err


def test_an_empty_tree_is_exit_2_not_an_empty_list(lsi, tmp_path, capsys):
    """FIX: no image at all is a broken reading; the matrix never gets [] ."""
    _write(tmp_path, "README.md", "nothing to build here\n")
    _write(tmp_path, "docker-compose.yml", "volumes:\n  data:\n")
    assert lsi.main(["--root", str(tmp_path), "--json"]) == 2
    assert capsys.readouterr().out == ""


def test_json_prints_the_entries_on_one_line(lsi, tmp_path, capsys):
    """FIX: --json is one line, because the workflow writes it to
    $GITHUB_OUTPUT as name=value: a pull names its image, a build its
    context, Dockerfile and (only when compose names one) target. Without
    --json, one name per line."""
    _write(tmp_path, "Dockerfile", "FROM python:3.11-slim\nFROM nginx:1.30-alpine\n")
    _write(tmp_path, "docker-compose.yml",
           "services:\n"
           "  app:\n"
           "    build: ./app\n"
           "  web:\n"
           "    build: {context: ./app, target: web}\n")
    _write(tmp_path, "app/Dockerfile", "FROM node:24-alpine AS web\n")
    assert lsi.main(["--root", str(tmp_path), "--json"]) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert json.loads(out) == [
        {"name": "nginx:1.30-alpine", "image": "nginx:1.30-alpine"},
        {"name": "python:3.11-slim", "image": "python:3.11-slim"},
        {"name": "app/Dockerfile", "context": "app", "dockerfile": "app/Dockerfile"},
        {"name": "app/Dockerfile (stage web)", "context": "app", "dockerfile": "app/Dockerfile",
         "target": "web"},
    ]
    assert lsi.main(["--root", str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "nginx:1.30-alpine", "python:3.11-slim", "app/Dockerfile", "app/Dockerfile (stage web)"]


def test_bases_prints_every_dockerfile_base_built_or_not(lsi, tmp_path, capsys, monkeypatch):
    """FIX: --bases is what a build host pulls before it builds: the bases of
    every Dockerfile, the ones compose builds included (the scan leaves those
    out, a host must not), stages and scratch still not images. It reads no
    compose file, so it runs where PyYAML is not installed."""
    _write(tmp_path, "docker-compose.yml",
           "services:\n"
           "  app:\n"
           "    build: ./app\n"
           "  db:\n"
           "    image: postgres:16-alpine\n")
    _write(tmp_path, "app/Dockerfile", "FROM node:24-alpine AS build\nFROM build\nFROM nginx:1.30-alpine\n")
    _write(tmp_path, "tools/Dockerfile", "FROM golang:1.23 AS b\nFROM scratch\n")
    expected = ["golang:1.23", "nginx:1.30-alpine", "node:24-alpine"]
    assert lsi.list_bases(str(tmp_path)) == expected
    monkeypatch.setattr(lsi, "yaml", None)
    assert lsi.main(["--root", str(tmp_path), "--bases"]) == 0
    assert capsys.readouterr().out.splitlines() == expected
    # The scan's listing does need the compose file, and says so.
    assert lsi.main(["--root", str(tmp_path), "--json"]) == 2
    assert "PyYAML is not installed" in capsys.readouterr().err


def test_bases_with_no_dockerfile_is_exit_2(lsi, tmp_path, capsys):
    """FIX: no base at all is a broken reading for --bases too."""
    _write(tmp_path, "docker-compose.yml", "services:\n  db:\n    image: postgres:16-alpine\n")
    assert lsi.main(["--root", str(tmp_path), "--bases"]) == 2
    assert capsys.readouterr().out == ""


# --- what it leaves out, one rule each -------------------------------------


def test_control_a_named_stage_is_not_an_image(lsi, tmp_path):
    """CONTROL: the stage rule. Removed, deps:latest and builder:latest are
    listed - names no registry holds."""
    _write(tmp_path, "Dockerfile",
           "FROM node:24-alpine AS deps\n"
           "FROM deps AS Builder\n"
           "FROM builder\n"
           "FROM nginx:1.30-alpine\n")
    assert _listed(lsi, tmp_path) == ["nginx:1.30-alpine", "node:24-alpine"]


def test_control_scratch_is_not_an_image(lsi, tmp_path):
    """CONTROL: the scratch rule. Removed, scratch:latest is listed."""
    _write(tmp_path, "Dockerfile", "FROM golang:1.23 AS build\nFROM scratch\n")
    assert _listed(lsi, tmp_path) == ["golang:1.23"]


def test_control_an_image_the_repo_builds_is_not_pulled(lsi, tmp_path):
    """CONTROL: the build rule. A service with build: names the tag it
    produces; neither it nor a service running that tag (in this file or
    another) pulls anything. Removed, example-backend:latest is listed."""
    _write(tmp_path, "docker-compose.yml",
           "services:\n"
           "  backend:\n"
           "    build: ./backend\n"
           "    image: example-backend:latest\n"
           "  worker:\n"
           "    image: example-backend\n"
           "  db:\n"
           "    image: postgres:16-alpine\n")
    _write(tmp_path, "docker-compose.peers.yml",
           "services:\n"
           "  peer:\n"
           "    image: example-backend:latest\n")
    _write(tmp_path, "backend/Dockerfile", "FROM python:3.11-slim\n")
    assert _listed(lsi, tmp_path) == ["postgres:16-alpine"]


def test_control_node_modules_is_not_walked(lsi, tmp_path):
    """CONTROL: a package's own Dockerfile is not this stack's image.
    Removed, ubuntu:18.04 is listed."""
    _write(tmp_path, "Dockerfile", "FROM python:3.11-slim\n")
    _write(tmp_path, "frontend/node_modules/some-package/Dockerfile", "FROM ubuntu:18.04\n")
    assert _listed(lsi, tmp_path) == ["python:3.11-slim"]


def test_control_a_nested_checkout_is_not_walked(lsi, tmp_path):
    """CONTROL: a git worktree inside the tree (a directory holding a .git
    file) is a second copy of the files, maybe an older one. Removed, its
    python:3.10-slim is listed."""
    _write(tmp_path, "Dockerfile", "FROM python:3.11-slim\n")
    _write(tmp_path, ".worktrees/feature/.git", "gitdir: /elsewhere/.git/worktrees/feature\n")
    _write(tmp_path, ".worktrees/feature/Dockerfile", "FROM python:3.10-slim\n")
    assert _listed(lsi, tmp_path) == ["python:3.11-slim"]


def test_root_is_required(lsi, capsys):
    """FIX: an installed module has no repository around it, so the command
    line names the tree it reads; with none it stops before reading anything."""
    with pytest.raises(SystemExit) as e:
        lsi.main([])
    assert e.value.code == 2
    assert "--root" in capsys.readouterr().err

