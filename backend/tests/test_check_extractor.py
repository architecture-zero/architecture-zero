"""check_extractor.sh: the extractor's locks hold, and a surface's own client
reads through it (2026-11-29).

Since az_core 1.2.0 the extractor is one image the core releases and each
deployed surface pins by digest. Its suite runs once, in the release, but each
surface's client (backend/app/text_extract.py) is its own file, and that suite
was where the client met a real server. The script is that meeting: in a gate
against a throwaway box started from the pinned image, after a deploy against
the box compose started. These drive it against a stand-in `docker` (a small
executable on a PATH that holds no other, which a lookup confirms before any
case runs), in a throwaway copy of the core holding the script and the sample
builder, and never against the real one. CI's image job runs it against real
boxes (ci.yml), a box with no locks among them.

FIX (each fails where the script is missing):
  - a throwaway box starts with every lock the compose files set, the client
    runs with no network and only the socket volume and two files, both
    read-only, and the box and its volume are removed after
  - --compose reads the one image a file pins by digest: a commented one is
    not read, the same one twice is one, none or two stop before any call
  - a lock that does not hold fails, names the box, runs no client, and the
    throwaway is still removed
  - a client that does not read as it should fails, and the box is removed
  - a box that never answers on its socket fails, with no lock check
  - a running box is checked as it is: nothing started, nothing removed, its
    socket volume read off its own mounts
  - a running box that does not run the pinned image fails before its locks
    are read; one that does passes
  - called wrongly, or from a copy of the core with no sample builder, it
    calls nothing
  - the script is LF-only ASCII with no eval
CONTROL (true with or without the script, by design):
  - the stand-in fails a lock check when told to: the instrument the lock
    case reads

They need bash. On Linux, where CI and a deployment run the script, a missing
bash FAILS them. On Windows they use the bash that Git for Windows installs
and skip, saying so, when there is none.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "backend" / "scripts" / "check_extractor.sh"
SAMPLES = REPO / "extractor" / "tests" / "sample_files.py"
PIN = "ghcr.io/architecture-zero/az-extractor@sha256:" + "ab" * 32
OTHER = "ghcr.io/architecture-zero/az-extractor@sha256:" + "cd" * 32
# The image the client runs in by default: the backend's base, by its digest
# (2026-12-01, Python 3.13; test_python_base.py holds the script to the
# Dockerfiles, and a bump of the base changes this line too).
CLIENT_IMAGE = ("python:3.13.18-slim-trixie@sha256:"
                "7249d5587b78209a006dc4a3b5340678f84ea729239193aa559962cd8c1fce50")

# The stand-in. Each call is one record in calls.log: its arguments split by
# \037 and ended by \036, so the client's multi-line program stays one
# argument. It answers from small files in $FAKE_DOCKER_STATE: lock_fails,
# client_fails, socket_down, volume (the box's socket volume), digests.
STUB = r"""#!/bin/sh
s="$FAKE_DOCKER_STATE"
for a in "$@"; do printf '%s\037' "$a" >> "$s/calls.log"; done
printf '\036' >> "$s/calls.log"
case "$1" in
  volume)
    [ "$2" = "create" ] && printf '%s' "$3" > "$s/volume"
    exit 0 ;;
  run)
    if [ "$2" = "-d" ]; then echo "0123456789ab"; exit 0; fi
    if [ -f "$s/client_fails" ]; then echo "AssertionError: the PDF's text did not come back" >&2; exit 1; fi
    echo "client: read"
    exit 0 ;;
  exec)
    case "$*" in
      *check_locks.py*)
        if [ -f "$s/lock_fails" ]; then echo "FAIL  no network interface but loopback"; exit 1; fi
        echo "14/14 locks hold"
        exit 0 ;;
    esac
    [ -f "$s/socket_down" ] && exit 1
    exit 0 ;;
  inspect)
    case "$*" in
      *Mounts*) cat "$s/volume" 2>/dev/null; exit 0 ;;
      *) echo "sha256:feedface"; exit 0 ;;
    esac ;;
  image)
    cat "$s/digests" 2>/dev/null
    exit 0 ;;
  logs) echo "box log"; exit 0 ;;
  rm) exit 0 ;;
esac
echo "docker stand-in: unexpected call" >&2
exit 64
"""

# A stand-in sleep, so the 30 s socket wait takes no time.
SLEEP = "#!/bin/sh\nexit 0\n"

LOCKS = ["--network", "none", "--read-only", "--tmpfs", "/tmp:size=16m", "--user", "10001:10001",
         "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--memory", "640m",
         "--cpus", "1.0", "--pids-limit", "64"]


def _bash(tmp_path):
    """(bash, the folders that go on the PATH beside the stand-ins), or
    (None, []) without a bash. Those folders hold the programs the script
    calls besides docker and sleep: dirname, basename, cat."""
    if os.name != "nt":
        bash = shutil.which("bash")
        if bash is None:
            return None, []
        tools = tmp_path / "tools"
        tools.mkdir()
        for tool in ("dirname", "basename", "cat"):
            found = shutil.which(tool)
            if found is None:
                pytest.fail("no `%s` on this machine - the script needs it" % tool)
            os.symlink(found, str(tools / tool))
        return bash, [str(tools)]
    # Git for Windows' own bash, the one under usr\bin (test_wait_backend_healthy.py says why).
    roots = []
    git = shutil.which("git")
    if git:
        here = Path(git).resolve().parent
        roots += [here.parent, here.parent.parent]
    roots.append(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git")
    for root in roots:
        if (root / "usr" / "bin" / "bash.exe").is_file():
            return (str(root / "usr" / "bin" / "bash.exe"),
                    [str(root / "usr" / "bin"), str(root / "mingw64" / "bin")])
    return None, []


class Outcome:
    def __init__(self, code, output, state):
        self.code, self.output, self._state = code, output, state

    @property
    def errors(self):
        return [ln for ln in self.output.splitlines() if ln.startswith("::error::")]

    @property
    def calls(self):
        log = self._state / "calls.log"
        if not log.exists():
            return []
        records = log.read_bytes().decode("utf-8").split("\x1e")[:-1]
        return [r.split("\x1f")[:-1] for r in records]

    def verbs(self):
        """Each call as its first two words: ['run', '-d'], ['exec', 'NAME']..."""
        return [" ".join(c[:2]) for c in self.calls]

    def call(self, *start):
        found = [c for c in self.calls if c[:len(start)] == list(start)]
        assert len(found) == 1, (start, self.calls)
        return found[0]


@pytest.fixture
def core(tmp_path):
    """A throwaway copy of the core (the script and the sample builder), a
    client file outside it, a folder holding the stand-ins, and a runner
    whose PATH is that folder and the programs the script needs. Before any
    case runs, a lookup checks that the docker and sleep this bash finds on
    that PATH are the stand-ins."""
    bash, tools = _bash(tmp_path)
    if bash is None:
        if os.name == "nt":
            pytest.skip("no Git for Windows bash on this machine; CI runs these on Linux")
        pytest.fail("bash is not installed, so the script cannot run here - "
                    "and a deploy from this machine could not run it either")
    repo, bin_dir, state, elsewhere = (tmp_path / n for n in ("core", "bin", "state", "elsewhere"))
    for d in (bin_dir, state, elsewhere, repo / "backend" / "scripts", repo / "extractor" / "tests"):
        d.mkdir(parents=True)
    shutil.copyfile(SCRIPT, repo / "backend" / "scripts" / "check_extractor.sh")
    shutil.copyfile(SAMPLES, repo / "extractor" / "tests" / "sample_files.py")
    client = tmp_path / "surface" / "backend" / "app" / "text_extract.py"
    client.parent.mkdir(parents=True)
    client.write_bytes(b"# a surface's client\n")
    for name, text in (("docker", STUB), ("sleep", SLEEP)):
        stub = bin_dir / name
        stub.write_bytes(text.encode("ascii"))   # LF, on any platform
        stub.chmod(0o755)

    def env():
        e = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
        e["PATH"] = os.pathsep.join([str(bin_dir)] + tools)
        e["FAKE_DOCKER_STATE"] = state.as_posix()
        e["MSYS_NO_PATHCONV"] = "1"
        return e

    found = subprocess.run(
        [bash, "-c", '[ "$(command -v docker)" -ef "$1/docker" ] && [ "$(command -v sleep)" -ef "$1/sleep" ]',
         "lookup", bin_dir.as_posix()],
        env=env(), cwd=str(elsewhere), capture_output=True, text=True, timeout=60)
    if found.returncode != 0:
        pytest.fail("the docker or sleep this bash would call is not the stand-in - no case was run")

    class Core:
        root = repo

        def __init__(self):
            self.client = client.as_posix()

        def set(self, name, text=""):
            (state / name).write_bytes(text.encode("ascii"))

        def compose(self, text):
            p = tmp_path / "surface" / "docker-compose.yml"
            p.write_bytes(text.encode("ascii"))
            return p.as_posix()

        def run(self, *args, script=None):
            script = script or (repo / "backend" / "scripts" / "check_extractor.sh").as_posix()
            done = subprocess.run([bash, script, *args], env=env(), cwd=str(elsewhere),
                                  capture_output=True, text=True, timeout=120)
            return Outcome(done.returncode, done.stdout + done.stderr, state)

        def docker(self, *args):
            done = subprocess.run([bash, "-c", 'docker "$@"', "docker", *args], env=env(),
                                  cwd=str(elsewhere), capture_output=True, text=True, timeout=60)
            return done.returncode, done.stdout + done.stderr

    return Core()


def _mounts(call):
    return [call[i + 1] for i, a in enumerate(call) if a == "-v"]


# --- FIX ------------------------------------------------------------------------

def test_a_throwaway_box_has_every_lock_the_client_sees_two_files_and_both_go_after(core):
    r = core.run("--image", PIN, "--client", core.client)
    assert r.code == 0, r.output
    created = r.call("volume", "create")[2]
    box = r.call("run", "-d")
    assert box[box.index("--name") + 1].startswith("ci-extractor-box-")
    flags = box[2:box.index("-v")]
    assert flags[2:] == LOCKS, flags
    assert _mounts(box) == [created + ":/run/extractor"] and box[-1] == PIN
    name = box[box.index("--name") + 1]
    reader = [c for c in r.calls if c[:2] == ["run", "--rm"]]
    assert len(reader) == 1
    reader = reader[0]
    assert reader[reader.index("--network") + 1] == "none"
    # Neither root nor the box's own user, in the box's group: the path a
    # non-root backend takes (2026-11-30). As root it would prove nothing.
    assert reader[reader.index("--user") + 1] == "10002:10002"
    assert reader[reader.index("--group-add") + 1] == "10001"
    mounts = _mounts(reader)
    assert mounts[0] == created + ":/run/extractor"
    assert mounts[1].endswith("/surface/backend/app/text_extract.py:/check/text_extract.py:ro")
    assert mounts[2].endswith("/core/extractor/tests/sample_files.py:/check/sample_files.py:ro")
    assert len(mounts) == 3
    assert reader[reader.index("-w") + 1:reader.index("-w") + 5] == ["/check", CLIENT_IMAGE, "python", "-I"]
    assert ["exec", name, "python", "-I", "check_locks.py"] in r.calls
    assert ["rm", "-f", name] in r.calls and ["volume", "rm", created] in r.calls
    # Nothing runs after the clean-up: the box goes last.
    assert r.verbs()[-3:] == ["rm -f", "rm -f", "volume rm"]
    assert r.errors == []


def test_compose_names_the_one_pinned_image(core):
    path = core.compose(
        "services:\n"
        "  extractor:\n"
        "    # was ghcr.io/architecture-zero/az-extractor@sha256:%s\n"
        "    image: %s\n"
        "  other:\n"
        "    image: \"%s\"   # the same image, named again\n" % ("cd" * 32, PIN, PIN))
    r = core.run("--compose", path, "--client", core.client)
    assert r.code == 0, r.output
    assert r.call("run", "-d")[-1] == PIN


@pytest.mark.parametrize("text, count", [
    ("services:\n  extractor:\n    build: ./extractor\n", 0),
    ("services:\n  a:\n    image: %s\n  b:\n    image: %s\n" % (PIN, OTHER), 2),
])
def test_compose_that_pins_none_or_two_stops_before_any_call(core, text, count):
    r = core.run("--compose", core.compose(text), "--client", core.client)
    assert r.code == 1, r.output
    assert r.calls == []
    assert len(r.errors) == 1 and "pins %d az-extractor images" % count in r.errors[0]


def test_a_lock_that_does_not_hold_fails_runs_no_client_and_still_cleans_up(core):
    core.set("lock_fails")
    r = core.run("--image", PIN, "--client", core.client)
    assert r.code == 1, r.output
    assert len(r.errors) == 1 and "a lock does not hold in ci-extractor-box-" in r.errors[0]
    assert "FAIL  no network interface but loopback" in r.output
    assert not any(c[:2] == ["run", "--rm"] for c in r.calls)
    assert r.verbs()[-1] == "volume rm"


def test_a_client_that_does_not_read_fails_and_the_box_goes(core):
    core.set("client_fails")
    r = core.run("--image", PIN, "--client", core.client)
    assert r.code == 1, r.output
    assert len(r.errors) == 1 and "the client did not read through" in r.errors[0]
    assert "the PDF's text did not come back" in r.output
    assert r.verbs()[-1] == "volume rm"


def test_a_box_that_never_answers_fails_with_no_lock_check(core):
    core.set("socket_down")
    r = core.run("--image", PIN, "--client", core.client)
    assert r.code == 1, r.output
    assert len(r.errors) == 1 and "never answered on its socket in 30 s" in r.errors[0]
    probes = [c for c in r.calls if c[0] == "exec"]
    assert len(probes) == 30 and not any("check_locks.py" in c for c in probes)
    assert r.verbs()[-1] == "volume rm"


def test_a_running_box_is_checked_as_it_is(core):
    core.set("volume", "uan_extractor_socket")
    r = core.run("--container", "uan_extractor", "--client", core.client)
    assert r.code == 0, r.output
    assert not any(c[0] in ("volume", "image") or c[:2] == ["run", "-d"] for c in r.calls)
    assert ["rm", "-f", "uan_extractor"] not in r.calls
    assert ["exec", "uan_extractor", "python", "-I", "check_locks.py"] in r.calls
    reader = [c for c in r.calls if c[:2] == ["run", "--rm"]][0]
    assert _mounts(reader)[0] == "uan_extractor_socket:/run/extractor"


def test_a_running_box_on_another_image_fails_before_its_locks(core):
    core.set("volume", "az_extractor_socket")
    core.set("digests", OTHER + " ")
    r = core.run("--container", "az_extractor", "--compose",
                 core.compose("services:\n  extractor:\n    image: %s\n" % PIN), "--client", core.client)
    assert r.code == 1, r.output
    assert len(r.errors) == 1 and "az_extractor does not run " + PIN in r.errors[0]
    assert not any(c[0] == "exec" for c in r.calls)


def test_a_running_box_on_the_pinned_image_passes(core):
    core.set("volume", "az_extractor_socket")
    core.set("digests", "ghcr.io/architecture-zero/az-extractor@sha256:%s %s " % ("ef" * 32, PIN))
    r = core.run("--container", "az_extractor", "--image", PIN, "--client", core.client)
    assert r.code == 0, r.output
    assert "az_extractor runs " + PIN in r.output
    assert r.call("image", "inspect")[-1] == "sha256:feedface"


@pytest.mark.parametrize("args", [
    (), ("--client",), ("--image", PIN), ("--client", "x", "--client", "y"),
    ("--image", PIN, "--compose", "f", "--client", "x"), ("--box", "x", "--client", "y"),
])
def test_called_wrongly_it_calls_nothing(core, args):
    r = core.run(*args)
    assert r.code == 2, r.output
    assert r.calls == []
    assert "usage: check_extractor.sh" in r.output


def test_a_missing_client_or_sample_builder_calls_nothing(core):
    r = core.run("--image", PIN, "--client", core.client + ".missing")
    assert r.code == 1 and r.calls == [], r.output
    assert "is not a file" in r.errors[0]
    (core.root / "extractor" / "tests" / "sample_files.py").unlink()
    r = core.run("--image", PIN, "--client", core.client)
    assert r.code == 1 and r.calls == [], r.output
    assert "no sample builder" in r.errors[0]


def test_the_script_is_lf_only_ascii_with_no_eval():
    raw = SCRIPT.read_bytes()
    assert raw.startswith(b"#!/usr/bin/env bash\n")
    assert b"\r" not in raw, "a CRLF shell script dies at its first line on Linux"
    text = raw.decode("ascii")                     # raises on anything else
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("eval" in ln.split() or "`" in ln for ln in code)
    assert "set -euo pipefail" in code


# --- CONTROL --------------------------------------------------------------------

def test_control_the_stand_in_fails_a_lock_check_when_told_to(core):
    assert core.docker("exec", "box", "python", "-I", "check_locks.py")[0] == 0
    core.set("lock_fails")
    assert core.docker("exec", "box", "python", "-I", "check_locks.py")[0] == 1
