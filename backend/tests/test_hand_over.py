"""hand_over.sh: the folders and named volumes a deployment's containers
write are handed to the user those containers run as (2026-12-15).

Every container in the stack runs as a user of its own, and a folder it
writes keeps its owner on the host, so a folder root made stops the container
at its first write. The script reads one list (this repository's is
hand-over.txt) and hands each entry over: as root on the host (a restore onto
a new host that cannot reach a registry), or as anyone else in one throwaway
container (a deploy user with Docker and no sudo). Either way every chown
carries -h and find never follows a link: a link inside a folder is handed
over as the link, and its target, anywhere on the host, stays as it was.
And chown runs inside each file's own folder (find -execdir), naming the file
alone, so a folder swapped for a link mid-run cannot steer it elsewhere.

These drive it against stand-ins on a PATH that holds no other (a lookup
confirms each before any case runs): a `docker` that logs every call and
refuses any it does not expect, an `id` that answers for the caller (0 as
root, 1500:1600 otherwise) and for one named user, `ops` (4242:4343), and a
`chown` and an `install` that log every call and change no owner. The host's
own sh, find and wc run, so the root cases read what a real find hands to
chown. Nothing here reaches a real docker or changes a real owner. The
container's side runs for real in CI's image job (.github/scripts/
check_nonroot.sh hands a volume root made to the backend's user with it).

FIX (each fails where the script, or the change around it, is missing):
  - not root: one docker run, removed on exit, with no network, no capability
    but CHOWN and DAC_READ_SEARCH, a read-only root, every entry mounted at
    its own /h/N, the image, the owner's ids; every chown in the program it
    runs carries -h and runs by -execdir, every find -P; nothing is made on
    the host
  - not root: HAND_OVER_TO names the owner by user name or UID:GID, and
    HAND_OVER_IMAGE the image
  - root: a missing folder is made with the owner, everything under a folder
    that is not the owner's goes to chown, every chown carries -h and names
    files in the folder it runs in by name alone, and no container runs
  - root: a symbolic link inside a folder goes to chown as the link (with -h)
    and nothing it points to is named
  - root: a listed path that is itself a link is refused with nothing changed
  - root: a volume's folder is read off docker, the volume made first when
    the stand-in says it is missing
  - root: a pattern entry hands over only the matching regular files directly
    in its folder, and never the folder itself
  - the list: comments, blank lines, CRLF and a last line with no newline
    read as they should; a malformed entry, an empty list and a missing list
    are each refused before anything changes
  - the owner: root without HAND_OVER_TO, an owner of uid 0, an empty, unknown
    or malformed HAND_OVER_TO are each refused before anything changes
  - root with a relative folder or an empty entry on PATH (which find
    -execdir refuses) is refused before anything changes
  - a pattern entry whose folder is missing is skipped, said so, and neither
    made nor mounted
  - the default image is the core's Python base (the one every Python image
    here builds on); the script is LF-only ASCII with no eval
  - hand-over.txt is the compose file's read-write bind mounts and reads; the
    core-scripts action, CI's core-scripts job and the package README name
    the script; the runbook hands over with it
CONTROL (true with or without the script, by design):
  - the stand-ins refuse what they do not expect: the instrument the refusal
    cases read
  - this host's find -P lists a link as itself and does not go through it:
    the instrument the link cases read

They need bash. On Linux, where CI and a deployment run the script, a missing
bash FAILS them. On Windows they use the bash that Git for Windows installs
and skip, saying so, when there is none; a case that needs a symbolic link
skips where the host cannot make one.
"""
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "backend" / "scripts" / "hand_over.sh"
LIST = REPO / "hand-over.txt"
COMPOSE = REPO / "docker-compose.yml"
RUNBOOK = REPO / "docs" / "runbook.md"
ACTION = REPO / ".github" / "actions" / "core-scripts" / "action.yml"
CI = REPO / ".github" / "workflows" / "ci.yml"
PACKAGE_README = REPO / "packages" / "az-core" / "README.md"

# The ids the stand-in `id` answers. Neither may be the uid this suite runs
# as: the root cases read which files a real find sees as not the owner's.
CALLER = ("1500", "1600")
OPS = ("4242", "4343")
# The container's locks, in the order the script gives them.
LOCKS = ["--network", "none", "--user", "0:0", "--read-only", "--cap-drop", "ALL",
         "--cap-add", "CHOWN", "--cap-add", "DAC_READ_SEARCH",
         "--security-opt", "no-new-privileges:true"]
INSPECT = ["volume", "inspect", "-f", "{{.Mountpoint}}"]

# Each logging stand-in writes one record per call: its arguments split by
# \037 and ended by \036, so the container's multi-line program stays one
# argument.
LOG = 'for a in "$@"; do printf \'%s\\037\' "$a" >> "$s/LOGNAME"; done\nprintf \'\\036\' >> "$s/LOGNAME"\n'

DOCKER = "#!/bin/sh\ns=\"$FAKE_STATE\"\n" + LOG.replace("LOGNAME", "docker.log") + r"""
case "$1" in
  run) exit 0 ;;
  rm) [ "$2" = "-f" ] && exit 0 ;;
  volume)
    case "$2" in
      inspect)
        if [ "$3" = "-f" ] && [ "$4" = "{{.Mountpoint}}" ] && [ "$#" -eq 5 ]; then
          [ -d "$s/volumes/$5" ] || { echo "Error response from daemon: get $5: no such volume" >&2; exit 1; }
          cd "$s/volumes/$5" && pwd
          exit 0
        fi ;;
      create)
        [ "$#" -eq 3 ] && mkdir -p "$s/volumes/$3" && echo "$3" && exit 0 ;;
    esac ;;
esac
echo "docker stand-in: unexpected call" >&2
exit 64
"""

ID = r"""#!/bin/sh
s="$FAKE_STATE"
printf '%s\n' "$*" >> "$s/id.log"
case "$*" in
  "-u") cat "$s/uid"; exit 0 ;;
  "-g") cat "$s/gid"; exit 0 ;;
  "-u ops") echo 4242; exit 0 ;;
  "-g ops") echo 4343; exit 0 ;;
  "-u root"|"-g root") echo 0; exit 0 ;;
esac
echo "id: '$*': no such user" >&2
exit 1
"""

# chown's record starts with the folder it ran in: find -execdir runs it
# there, with each file's name alone.
CHOWN = ("#!/bin/sh\ns=\"$FAKE_STATE\"\nprintf '%s\\037' \"$(pwd -P)\" >> \"$s/chown.log\"\n"
         + LOG.replace("LOGNAME", "chown.log") + "exit 0\n")

INSTALL = "#!/bin/sh\ns=\"$FAKE_STATE\"\n" + LOG.replace("LOGNAME", "install.log") + r"""
if [ "$#" -eq 6 ] && [ "$1" = "-d" ] && [ "$2" = "-o" ] && [ "$4" = "-g" ]; then
  mkdir -p "$6"
  exit $?
fi
echo "install stand-in: unexpected call" >&2
exit 64
"""

STUBS = {"docker": DOCKER, "id": ID, "chown": CHOWN, "install": INSTALL}


def _bash(tmp_path):
    """(bash, the folders that go on the PATH beside the stand-ins), or
    (None, []) without a bash. Those folders hold the programs the script and
    the stand-ins call besides the stand-ins: sh, find, wc, mkdir, cat."""
    if os.name != "nt":
        bash = shutil.which("bash")
        if bash is None:
            return None, []
        tools = tmp_path / "tools"
        tools.mkdir()
        for tool in ("sh", "find", "wc", "mkdir", "cat"):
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


def _records(path):
    if not path.exists():
        return []
    return [r.split("\x1f")[:-1] for r in path.read_bytes().decode("utf-8").split("\x1e")[:-1]]


class Outcome:
    def __init__(self, code, output, state):
        self.code, self.output, self._state = code, output, state

    @property
    def docker(self):
        return _records(self._state / "docker.log")

    @property
    def chown(self):
        """Each chown call's arguments."""
        return [c[1:] for c in _records(self._state / "chown.log")]

    @property
    def install(self):
        return _records(self._state / "install.log")

    @property
    def chowned(self):
        """Every file any chown call was given, as the path it names: each
        call runs in a folder (the record's first field) and names files in
        it as ./NAME, and nothing else."""
        out = []
        for c in _records(self._state / "chown.log"):
            for name in c[3:]:
                assert name.startswith("./") and "/" not in name[2:], c
                out.append(c[0] + "/" + name[2:])
        return out

    def container(self):
        """The one docker run, in its parts."""
        runs = [c for c in self.docker if c[0] == "run"]
        assert len(runs) == 1, self.docker
        c = runs[0]
        assert c[:3] == ["run", "--rm", "--name"], c
        i, flags, env, mounts = 4, [], [], []
        while c[i] != "-e":
            flags.append(c[i])
            i += 1
        while c[i] == "-e":
            env.append(c[i + 1])
            i += 2
        while c[i] == "-v":
            mounts.append(c[i + 1])
            i += 2
        assert c[i + 1:i + 3] == ["sh", "-c"] and c[i + 4] == "hand_over", c
        return {"name": c[3], "flags": flags, "env": env, "mounts": mounts,
                "image": c[i], "program": c[i + 3], "args": c[i + 5:]}


@pytest.fixture
def box(tmp_path):
    """A throwaway checkout, a folder outside it, a folder holding the
    stand-ins, and a runner whose PATH is that folder and the programs the
    script needs. Before any case runs, a lookup checks that the docker, id,
    chown and install this bash finds on that PATH are the stand-ins."""
    bash, tools = _bash(tmp_path)
    if bash is None:
        if os.name == "nt":
            pytest.skip("no Git for Windows bash on this machine; CI runs these on Linux")
        pytest.fail("bash is not installed, so the script cannot run here - "
                    "and a deploy from this machine could not run it either")
    if hasattr(os, "getuid") and str(os.getuid()) in (CALLER[0], OPS[0]):
        pytest.fail("this suite runs as uid %s, which the stand-in `id` names too" % os.getuid())
    checkout, bin_dir, state, elsewhere, outside = (
        tmp_path / n for n in ("checkout", "bin", "state", "elsewhere", "outside"))
    for d in (checkout, bin_dir, state / "volumes", elsewhere, outside):
        d.mkdir(parents=True)
    for name, text in STUBS.items():
        stub = bin_dir / name
        stub.write_bytes(text.encode("ascii"))   # LF, on any platform
        stub.chmod(0o755)
    (state / "uid").write_bytes(b"1500\n")
    (state / "gid").write_bytes(b"1600\n")

    def env(extra=None):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "HAND_OVER_"))}
        e["PATH"] = os.pathsep.join([str(bin_dir)] + tools)
        e["FAKE_STATE"] = state.as_posix()
        e["MSYS_NO_PATHCONV"] = "1"
        e.update(extra or {})
        return e

    found = subprocess.run(
        [bash, "-c", 'for t in docker id chown install; do [ "$(command -v "$t")" -ef "$1/$t" ] || exit 1; done',
         "lookup", bin_dir.as_posix()],
        env=env(), cwd=str(elsewhere), capture_output=True, text=True, timeout=60)
    if found.returncode != 0:
        pytest.fail("a docker, id, chown or install this bash would call is not the stand-in - no case was run")

    class Box:
        dir = checkout
        out = outside
        volumes = state / "volumes"

        def as_root(self):
            (state / "uid").write_bytes(b"0\n")
            (state / "gid").write_bytes(b"0\n")

        def posix(self, path):
            """The folder as bash names it, every link in its path resolved
            (/c/... on Windows), which is how the script and chown's
            stand-in name it."""
            done = subprocess.run([bash, "-c", 'cd "$1" && pwd -P', "posix", Path(path).as_posix()],
                                  env=env(), capture_output=True, text=True, timeout=60)
            assert done.returncode == 0, done.stderr
            return done.stdout.strip()

        def files(self, *rels):
            for rel in rels:
                p = checkout / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"x\n")

        def link(self, at, target):
            try:
                os.symlink(str(target), str(at), target_is_directory=Path(target).is_dir())
            except (OSError, NotImplementedError) as e:
                pytest.skip("this host cannot make a symbolic link (%s); CI runs this on Linux" % e)
            seen = subprocess.run([bash, "-c", '[ -L "$1" ]', "link", Path(at).as_posix()],
                                  env=env(), capture_output=True, timeout=60)
            if seen.returncode != 0:
                pytest.skip("this host's bash does not see %s as a link; CI runs this on Linux" % at.name)

        def volume(self, name, *files):
            (state / "volumes" / name).mkdir()
            for f in files:
                (state / "volumes" / name / f).write_bytes(b"x\n")

        def write_list(self, text, name="list.txt"):
            data = text if isinstance(text, bytes) else text.encode("ascii")
            (checkout / name).write_bytes(data)

        def run(self, list_path="list.txt", to=None, image=None, path_tail=None):
            extra = {}
            if to is not None:
                extra["HAND_OVER_TO"] = to
            if image is not None:
                extra["HAND_OVER_IMAGE"] = image
            argv = [bash, SCRIPT.as_posix(), list_path, checkout.as_posix()]
            if path_tail is not None:
                # Added inside bash, so the entry reaches the script as given.
                argv = [bash, "-c", 'PATH="$PATH$1"; shift; exec "$BASH" "$@"', "run",
                        path_tail] + argv[1:]
            done = subprocess.run(argv, env=env(extra), cwd=str(elsewhere),
                                  capture_output=True, text=True, timeout=120)
            return Outcome(done.returncode, done.stdout + done.stderr, state)

        def call(self, *argv):
            """A program called directly, as the script would find it. The
            call is one quoted line for bash to split: Git for Windows' bash
            expands braces and globs in a bare word of its Windows command
            line ({{.Mountpoint}} arrives as .Mountpoint), and the script's
            own calls are made inside bash, where nothing does."""
            line = "exec " + " ".join(shlex.quote(a) for a in argv)
            done = subprocess.run([bash, "-c", line], env=env(),
                                  cwd=str(elsewhere), capture_output=True, text=True, timeout=60)
            return done.returncode, done.stdout

    return Box()


def _python_base():
    """The one Python base every Python image here builds on (as
    test_python_base.py reads it)."""
    from az_core import scanned_images
    bases = {b for b in scanned_images.list_bases(str(REPO)) if b.startswith("python:")}
    assert len(bases) == 1, sorted(bases)
    return bases.pop()


def _all_h(outcome, owner):
    assert outcome.chown, outcome.output
    for call in outcome.chown:
        assert call[:2] == ["-h", "%s:%s" % owner], call


def _nothing_changed(outcome, box, *missing):
    assert outcome.code == 2, outcome.output
    assert "nothing was handed over" in outcome.output
    assert outcome.docker == [] and outcome.chown == [] and outcome.install == []
    for rel in missing:
        assert not (box.dir / rel).exists(), rel


# --- FIX: not root, one container --------------------------------------------------

def test_not_root_one_container_every_entry_mounted_every_chown_with_h(box):
    box.files("backend/data/app.db", "radio/a.liq")
    out = box.posix(box.out)
    box.write_list("backend/data\nkb\nvolume:watcher-state\nradio *.liq *.m3u\ngone *.liq\n%s\n" % out)
    r = box.run()
    assert r.code == 0, r.output
    run = r.container()
    assert run["name"].startswith("hand-over-")
    assert r.docker[-1] == ["rm", "-f", run["name"]]
    assert [c[0] for c in r.docker] == ["run", "rm"]
    assert run["flags"] == LOCKS
    assert run["env"] == ["U=1500", "G=1600"]   # the caller, with no HAND_OVER_TO
    d = box.posix(box.dir)
    assert run["mounts"] == [d + "/backend/data:/h/1", d + "/kb:/h/2", "watcher-state:/h/3",
                             d + "/radio:/h/4", out + ":/h/5"]
    assert run["image"] == _python_base()
    assert run["args"] == ["d", "backend/data", "/h/1", "d", "kb", "/h/2",
                           "d", "volume:watcher-state", "/h/3",
                           "f", "radio *.liq *.m3u", "/h/4", "2", "*.liq", "*.m3u",
                           "d", out, "/h/5"]
    program = run["program"]
    assert len(re.findall(r"\bchown\b", program)) == len(re.findall(r"-execdir chown -h ", program)) == 2
    assert len(re.findall(r"\bfind\b", program)) == len(re.findall(r"\bfind -P ", program)) == 2
    assert not re.search(r"-exec\b", program)
    # Nothing on the host: no chown, no install, no folder made here (docker's
    # mount makes kb in the real run, and the program hands it over).
    assert r.chown == [] and r.install == []
    assert not (box.dir / "kb").exists() and not (box.dir / "gone").exists()
    assert "gone *.liq: gone is not a folder here, skipped" in r.output


@pytest.mark.parametrize("to,env", [
    ("ops", ["U=4242", "G=4343"]),
    ("7:8", ["U=7", "G=8"]),
    ("010:020", ["U=10", "G=20"]),
])
def test_not_root_hands_to_the_owner_named(box, to, env):
    box.write_list("kb\n")
    r = box.run(to=to)
    assert r.code == 0, r.output
    assert r.container()["env"] == env


def test_not_root_runs_the_image_named(box):
    image = "registry.example/tools@sha256:" + "ab" * 32
    box.write_list("kb\n")
    r = box.run(image=image)
    assert r.code == 0, r.output
    assert r.container()["image"] == image


# --- FIX: root, on the host --------------------------------------------------------

def test_root_a_missing_folder_is_made_with_the_owner_and_every_chown_carries_h(box):
    box.as_root()
    box.files("kb/a.md", "kb/sub/b.md")
    box.write_list("data\nkb\n")
    r = box.run(to="ops")
    assert r.code == 0, r.output
    d = box.posix(box.dir)
    assert r.install == [["-d", "-o", "4242", "-g", "4343", d + "/data"]]
    assert (box.dir / "data").is_dir()
    _all_h(r, OPS)
    assert {d + "/kb", d + "/kb/a.md", d + "/kb/sub", d + "/kb/sub/b.md"} <= set(r.chowned)
    assert "kb: 4 handed over to 4242:4343" in r.output
    assert r.docker == []


def test_root_a_link_inside_a_folder_is_handed_over_as_the_link(box):
    box.as_root()
    box.files("kb/a.md")
    (box.out / "secret.txt").write_bytes(b"x\n")
    (box.out / "dir").mkdir()
    (box.out / "dir" / "f").write_bytes(b"x\n")
    box.link(box.dir / "kb" / "to-file", box.out / "secret.txt")
    box.link(box.dir / "kb" / "to-dir", box.out / "dir")
    box.write_list("kb\n")
    r = box.run(to="ops")
    assert r.code == 0, r.output
    d, o = box.posix(box.dir), box.posix(box.out)
    _all_h(r, OPS)
    assert {d + "/kb/to-file", d + "/kb/to-dir"} <= set(r.chowned)
    assert not [p for p in r.chowned if p.startswith(o)]
    assert not [p for p in r.chowned if p.startswith(d + "/kb/to-dir/")]


def test_root_a_listed_path_that_is_a_link_is_refused_and_nothing_changes(box):
    box.as_root()
    (box.out / "f").write_bytes(b"x\n")
    box.link(box.dir / "linked", box.out)
    box.write_list("data\nlinked\nvolume:cache\n")
    r = box.run(to="ops")
    _nothing_changed(r, box, "data")
    assert "line 2 (linked): linked is a symbolic link" in r.output


def test_root_a_volume_is_read_off_docker_and_made_first_when_missing(box):
    box.as_root()
    box.volume("present", "f")
    box.write_list("volume:present\nvolume:absent\n")
    r = box.run(to="ops")
    assert r.code == 0, r.output
    assert r.docker == [INSPECT + ["present"], INSPECT + ["absent"],
                        ["volume", "create", "absent"], INSPECT + ["absent"]]
    present, absent = box.posix(box.volumes / "present"), box.posix(box.volumes / "absent")
    _all_h(r, OPS)
    assert {present, present + "/f", absent} <= set(r.chowned)
    assert r.install == []
    assert "volume:present: 2 handed over to 4242:4343" in r.output


def test_root_a_pattern_entry_hands_over_only_matching_files_directly_in_it(box):
    box.as_root()
    box.files("radio/a.liq", "radio/b.m3u", "radio/c.txt", "radio/sub/d.liq")
    (box.dir / "radio" / "folder.liq").mkdir()
    box.write_list("radio *.liq *.m3u\n")
    r = box.run(to="ops")
    assert r.code == 0, r.output
    d = box.posix(box.dir)
    _all_h(r, OPS)
    assert sorted(r.chowned) == [d + "/radio/a.liq", d + "/radio/b.m3u"]
    assert r.install == [] and r.docker == []
    assert "radio *.liq *.m3u: 2 handed over to 4242:4343" in r.output


# --- FIX: the list ------------------------------------------------------------------

def test_comments_blank_lines_crlf_and_a_last_line_with_no_newline(box):
    box.files("backend/data/app.db", "radio/a.liq")
    box.write_list(b"# what the stack writes\r\n\r\n   \r\n   # indented\r\nbackend/data\r\n"
                   b"\tvolume:cache  \r\nradio *.liq")
    r = box.run()
    assert r.code == 0, r.output
    run = r.container()
    d = box.posix(box.dir)
    assert run["mounts"] == [d + "/backend/data:/h/1", "cache:/h/2", d + "/radio:/h/3"]
    assert run["args"] == ["d", "backend/data", "/h/1", "d", "volume:cache", "/h/2",
                           "f", "radio *.liq", "/h/3", "1", "*.liq"]
    assert not [a for c in r.docker for a in c if "\r" in a]


MALFORMED = [
    ("volume:", "a volume with no name"),
    ("volume:cache extra", "a volume takes no patterns"),
    ("volume:-x", "-x is not a docker volume name"),
    ("-rf", "a path does not start with a dash"),
    ("data2:/etc", "a path holds no colon"),
    ("radio sub/*.liq", "holds no slash"),
    ("/", "the root folder is never handed over"),
    ("radio *.liq # the playlists", "a comment takes a line of its own"),
]


@pytest.mark.parametrize("line,reason", MALFORMED, ids=[m[0] for m in MALFORMED])
def test_a_malformed_entry_is_refused_before_anything_changes(box, line, reason):
    box.as_root()
    box.write_list("data\n%s\nkb\n" % line)
    r = box.run(to="ops")
    _nothing_changed(r, box, "data")
    assert "line 2" in r.output and reason in r.output


def test_a_malformed_entry_runs_no_container(box):
    box.write_list("kb\nvolume:\n")
    r = box.run()
    _nothing_changed(r, box, "kb")
    assert "line 2" in r.output


@pytest.mark.parametrize("text", ["# nothing but a comment\n\n", ""])
def test_a_list_that_names_nothing_is_refused(box, text):
    box.write_list(text)
    r = box.run()
    _nothing_changed(r, box)
    assert "names nothing to hand over" in r.output


def test_a_list_that_is_not_there_is_refused(box):
    r = box.run("no-such-list.txt")
    _nothing_changed(r, box)
    assert "no-such-list.txt is not a file" in r.output


# --- FIX: the owner -----------------------------------------------------------------

@pytest.mark.parametrize("as_root,to,reason", [
    (True, None, "HAND_OVER_TO must name the owner"),
    (True, "root", "the owner would be root"),
    (True, "0:0", "the owner would be root"),
    (False, "0:5", "the owner would be root"),
    (False, "000:1", "the owner would be root"),
    (False, "", "HAND_OVER_TO is set but empty"),
    (False, "nobody-here", "there is no such user"),
    (False, "1:2:3", "is neither"),
    (False, "-u", "is neither"),
    (False, "4294967295:1", "past the largest"),
])
def test_an_owner_that_is_root_or_unreadable_is_refused_before_anything(box, as_root, to, reason):
    if as_root:
        box.as_root()
    box.write_list("data\nvolume:cache\n")
    r = box.run(to=to)
    _nothing_changed(r, box, "data")
    assert reason in r.output


@pytest.mark.parametrize("tail", [":.", ":bin", "::/usr/bin"])
def test_root_with_a_relative_folder_on_path_is_refused_before_anything(box, tail):
    """find refuses -execdir under such a PATH, after the first entries would
    have been handed over; the script refuses it before any."""
    box.as_root()
    box.files("kb/a.md")
    box.write_list("data\nkb\n")
    r = box.run(to="ops", path_tail=tail)
    _nothing_changed(r, box, "data")
    assert "PATH holds a relative folder or an empty entry" in r.output


# --- FIX: a pattern entry whose folder is missing -----------------------------------

@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root"])
def test_a_pattern_entry_whose_folder_is_missing_is_skipped_not_made(box, as_root):
    if as_root:
        box.as_root()
    box.files("kb/a.md")
    box.write_list("gone *.liq\nkb\n")
    r = box.run(to="ops")
    assert r.code == 0, r.output
    assert "gone *.liq: gone is not a folder here, skipped" in r.output
    assert not (box.dir / "gone").exists()
    d = box.posix(box.dir)
    if as_root:
        assert r.install == []
        assert not [p for p in r.chowned if "/gone" in p]
    else:
        run = r.container()
        assert run["mounts"] == [d + "/kb:/h/1"]
        assert run["args"] == ["d", "kb", "/h/1"]


# --- FIX: the image, the script, and the places that name it ------------------------

def test_the_default_image_is_the_cores_python_base():
    text = SCRIPT.read_text(encoding="ascii")
    defaults = re.findall(r"\$\{HAND_OVER_IMAGE:-([^}]+)\}", text)
    assert defaults == [_python_base()], defaults


def test_the_script_is_lf_only_ascii_with_no_eval():
    raw = SCRIPT.read_bytes()
    assert raw.startswith(b"#!/usr/bin/env bash\n")
    assert b"\r" not in raw, "a CRLF shell script dies at its first line on Linux"
    text = raw.decode("ascii")                     # raises on anything else
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("eval" in ln.split() or "`" in ln for ln in code)
    assert "set -euo pipefail" in code


def test_the_cores_list_is_the_compose_files_read_write_bind_mounts():
    """Every service's mount that the host owns and the container writes: a
    bind mount (a host path) that is not read-only. The named volumes belong
    to their images' users and are not listed."""
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    named = set(compose.get("volumes") or {})
    written = set()
    for service in compose["services"].values():
        for mount in service.get("volumes") or []:
            assert isinstance(mount, str), mount    # the short form, as every mount here is
            source, _, rest = mount.partition(":")
            mode = rest.partition(":")[2]
            if source in named or "ro" in mode.split(","):
                continue
            written.add(source[2:] if source.startswith("./") else source)
    entries = [ln.split() for ln in LIST.read_text(encoding="ascii").splitlines()
               if ln.strip() and not ln.lstrip().startswith("#")]
    assert entries == [[p] for p in sorted(written)]
    assert not [e for e in entries if e[0].startswith("volume:") and e[0][7:] in named]


def test_the_cores_own_list_reads(box):
    box.files("backend/data/app.db")
    r = box.run(LIST.as_posix(), to="10001:10001")
    assert r.code == 0, r.output
    run = r.container()
    assert run["mounts"] == [box.posix(box.dir) + "/backend/data:/h/1"]
    assert run["env"] == ["U=10001", "G=10001"]


def test_the_places_that_name_the_cores_scripts_name_it():
    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    assert "hand_over.sh" in action["description"]
    (step,) = action["runs"]["steps"]
    checked = re.search(r"for f in (.*?); do", step["run"], re.S)
    assert checked and "hand_over.sh" in checked.group(1).split()
    ci = yaml.safe_load(CI.read_text(encoding="utf-8"))
    runs = "\n".join(s.get("run", "") for s in ci["jobs"]["core-scripts"]["steps"])
    checked = re.search(r"for f in ([^;]*); do", runs)
    assert checked and "hand_over.sh" in checked.group(1).split()
    readme = PACKAGE_README.read_text(encoding="utf-8")
    para = readme[readme.index("The deploy scripts every backend runs"):]
    para = para[:para.index("\n\n")]
    assert "`hand_over.sh`" in para


def test_the_runbook_hands_over_with_the_script():
    text = RUNBOOK.read_text(encoding="utf-8")
    assert "sudo HAND_OVER_TO=10001:10001 bash backend/scripts/hand_over.sh hand-over.txt" in text
    assert "chown -R 10001:10001" not in text


# --- CONTROL --------------------------------------------------------------------

def test_control_the_stand_ins_refuse_what_they_do_not_expect(box):
    assert box.call("docker", "pull", "alpine:3")[0] == 64
    assert box.call("docker", *INSPECT, "nothing-here")[0] == 1
    box.volume("here")
    code, out = box.call("docker", *INSPECT, "here")
    assert code == 0 and out.strip() == box.posix(box.volumes / "here")
    assert box.call("id", "-u", "nobody-here")[0] == 1
    assert box.call("id", "-u", "ops") == (0, "4242\n")
    assert box.call("install", "-m", "0755", "x")[0] == 64


def test_control_find_lists_a_link_as_itself_and_does_not_go_through_it(box):
    (box.out / "f").write_bytes(b"x\n")
    (box.dir / "kb").mkdir()
    box.link(box.dir / "kb" / "to-out", box.out)
    kb = box.posix(box.dir / "kb")
    code, out = box.call("find", "-P", kb)
    assert code == 0
    assert sorted(out.splitlines()) == [kb, kb + "/to-out"]
