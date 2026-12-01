"""Each pinned package's own repository advisories, read where they are published.

pip-audit and npm audit read the global advisory databases. A project can
publish an advisory in its own GitHub repository first (a repository advisory),
and until GitHub reviews it into the global database it reaches neither that
database nor OSV: a scan of the pins passes while a pin sits in the affected
range. FastAPI's GHSA-f56c-v883-vx8r (published 2026-11-17) was such a window,
with pydantic's four, React's and ws's in the same week; advisory_floors holds
a floor for each one somebody found by hand. This reads them all, for every
pin, every day (az_core 1.7.0, 2026-11-30, the fleet desk's Stage 4).

For each pinned package: its source repository from its registry (PyPI's
project URLs, npm's repository field), that repository's published security
advisories from GitHub's API, and every one whose vulnerable range holds the
pin. Python pins come from a requirements file (`name==version` lines); npm
pins from a package-lock.json, its production tree only (the entries the lock
marks dev are build and test tooling that never ships).

Exit 1: a pin sits in an advisory's range that is not accepted with a reason
(--accept GHSA-xxxx-xxxx-xxxx=reason). An accepted advisory that no longer
holds any pin is named, so an acceptance does not outlive its reason.
Exit 2: a registry or a repository could not be read (a network failure, a
rate limit): a scan that read nothing must not pass. A package whose registry
names no GitHub repository, or a range this cannot read, is listed and does
not fail; the global scan still covers it, and the gap is named, not hidden.

Standard library only. The GitHub token (GH_TOKEN or GITHUB_TOKEN) raises the
API's rate limit; nothing is written.

  python -m az_core.repo_advisories --requirements backend/requirements.txt \\
      --installed --package-lock frontend/package-lock.json [--accept GHSA-...=reason] [--json]

--installed adds every Python package installed in this environment (the
transitive tree; each surface's requirements file pins only its 15 to 22
direct names), as pip-audit resolves it. Run it where the image's packages
are installed.
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

_PIN = re.compile(r"^\s*([A-Za-z0-9_.-]+)(\[[^\]]*\])?==([0-9][^\s;#]*)")
_GITHUB = re.compile(r"github\.com[/:]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
_PRE = {"dev": -4, "a": -3, "alpha": -3, "b": -2, "beta": -2, "c": -1, "rc": -1, "pre": -1, "preview": -1}


class Unreadable(Exception):
    """A registry or a repository could not be read."""


class NotFound(Unreadable):
    """The address answered 404: the registry names a repository that is not
    there (moved, private, deleted). A gap, not a failure to read."""


# GitHub paths that are not a repository: a registry's funding or profile link
# (pydantic's PyPI page names github.com/sponsors/<who>, read 2026-11-30).
_NOT_REPOS = {"sponsors", "orgs", "users", "features", "marketplace", "settings", "apps",
              "topics", "collections", "about", "enterprise", "pricing", "security", "login"}


# -- pins ------------------------------------------------------------------------

def normalize(name, ecosystem):
    """pip names compare case- and separator-blind (PEP 503); npm names exactly."""
    return re.sub(r"[-_.]+", "-", name).lower() if ecosystem == "pip" else name


def requirement_pins(text):
    """{name: version} for every `name==version` line (extras allowed)."""
    found = {}
    for line in text.splitlines():
        m = _PIN.match(line)
        if m:
            found[normalize(m.group(1), "pip")] = m.group(3)
    return found


# This package itself. It is the fleet's own code, installed from a hashed wheel,
# not from PyPI, and the name there is not ours (unclaimed, read 2026-11-30): a
# stranger who took it would have their repository read in its place.
_SELF = "az-core"


def installed_pins():
    """{name: version} for every distribution installed in this environment:
    the transitive tree a requirements file's few direct pins pull in (each
    surface pins 15 to 22 names, read 2026-11-30), as pip-audit resolves it.
    This package is left out (_SELF)."""
    from importlib import metadata
    found = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name") if dist.metadata else None
        if name and normalize(name, "pip") != _SELF:
            found[normalize(name, "pip")] = dist.version
    return found


def lock_pins(lock):
    """{name: {versions}} for the production tree of a package-lock (v2 or v3):
    every installed package the lock does not mark dev, the root left out."""
    found = {}
    for path, entry in (lock.get("packages") or {}).items():
        if not path or entry.get("dev") or entry.get("link") or "version" not in entry:
            continue
        name = entry.get("name") or path.rsplit("node_modules/", 1)[-1]
        found.setdefault(name, set()).add(entry["version"])
    return found


# -- versions and ranges ----------------------------------------------------------

def version_key(text, ecosystem):
    """A sortable key for a version, or None when it cannot be read. pip: release
    numbers, then dev < a < b < rc < final < post. npm: release numbers, then a
    pre-release (anything after "-") sorts before the release, by its text."""
    text = text.strip().lstrip("vV")
    if ecosystem == "npm":
        m = re.fullmatch(r"(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?", text)
        if not m:
            return None
        release = tuple(int(p) for p in m.group(1).split("."))
        release = release + (0,) * (4 - len(release))
        pre = m.group(2)
        return (release, (0, "") if pre is None else (-1, pre), 0)
    m = re.fullmatch(r"(\d+(?:\.\d+)*)(?:[-_.]?(dev|alpha|a|beta|b|c|rc|pre|preview)[-_.]?(\d*))?"
                     r"(?:[-_.]?(?:post|rev|r)[-_.]?(\d*))?(?:[-_.]?dev[-_.]?(\d*))?(?:\+[0-9A-Za-z.]+)?",
                     text.lower())
    if not m:
        return None
    release = tuple(int(p) for p in m.group(1).split("."))
    release = release + (0,) * (4 - len(release))
    # groups: 1 release, 2 pre-release tag, 3 its number, 4 post number, 5 dev number
    if m.group(2):
        pre = (_PRE[m.group(2)], int(m.group(3) or 0))
    elif m.group(5) is not None:
        pre = (_PRE["dev"], int(m.group(5) or 0))
    else:
        pre = (0, 0)
    post = int(m.group(4) or 0) + (1 if m.group(4) is not None else 0)
    return (release, pre, post)


_CLAUSES = re.compile(r"(>=|<=|>|<|=)\s*([0-9vV][^\s,]*)")
_EVERY = {"*", "all", "any", "x"}


def _plain(range_text):
    """A range as the clauses this reads. The signs for at most and at least
    as <= and >= (Pillow's GHSA-phj9-mv4w-65pm is written with the sign,
    2026-11-30); "*" or "all" as every version, ">= 0" (ecdsa's
    GHSA-wj6h-64fc-37mp and pydantic's GHSA-5jqp-qgf6-3pvh: past a fix it
    names, the pin is a gap like any open range, and with no fix a finding);
    "0.15.0 and earlier" as "<= 0.15.0" (h11's GHSA-vqfr-h8mv-ghfj)."""
    t = (range_text or "").replace(chr(0x2264), "<=").replace(chr(0x2265), ">=").strip()
    if t.lower() in _EVERY:
        return ">= 0"
    m = re.fullmatch(r"(v?\d[^\s,]*)\s+(?:and|or)\s+(?:earlier|below|lower|prior)", t, re.I)
    return "<= " + m.group(1) if m else t


def _wildcard(op, text):
    """A clause whose version ends in .x, as a plain one: <=3.11.x is <3.12,
    <3.11.x is <3.11, >=3.0.x is >=3.0 (apscheduler's GHSA-2r6w-vc63-g3hx
    reads ">=3.0.0, <=3.11.x"). Anything else as it was."""
    m = re.fullmatch(r"(\d+(?:\.\d+)*)\.[xX*]", text)
    if not m:
        return op, text
    head = [int(p) for p in m.group(1).split(".")]
    if op == "<=":
        head[-1] += 1
        return "<", ".".join(map(str, head))
    if op in ("<", ">="):
        return op, ".".join(map(str, head))
    if op == ">":
        head[-1] += 1
        return ">=", ".".join(map(str, head))
    return op, text


def clauses(range_text):
    """[(op, version)] of a range, clauses split by commas or spaces
    (">= 1.0, < 2.0" and ">=1.1.0 <1.21.0" both occur), a trailing .x read as
    a whole line, or None when any part is not a clause (a bare version list).
    Read through _plain first."""
    range_text = _plain(range_text)
    found = _CLAUSES.findall(range_text or "")
    leftover = _CLAUSES.sub("", range_text or "").replace(",", "").strip()
    return [_wildcard(op, v) for op, v in found] if found and not leftover else None


def open_ended_past_fix(version, range_text, patched, ecosystem):
    """True when a range has no upper bound and the pin is at or past every
    patched version it names: the advisory's own data left the bound out
    (starlette's GHSA-v5gw-mw7f-84px reads ">=0.13.5", fixed in 0.27.0)."""
    parts = clauses(range_text)
    if not parts or any(op in ("<", "<=", "=") for op, _ in parts):
        return False
    have = version_key(version, ecosystem)
    # patched_versions is written as "46.0.7", ">= 46.0.7" or "1.8.2, 1.7.4"
    # (cryptography's carry the operator, read 2026-11-30).
    fixes = [version_key(re.sub(r"^\s*(>=|=)\s*", "", v), ecosystem)
             for v in (patched or "").split(",") if v.strip()]
    return bool(have and fixes and None not in fixes and all(have >= f for f in fixes))


def exact_list(range_text):
    """The versions of a range written as a bare list of whole versions
    ("4.4.2", "13.0.0, 13.0.1, 13.2.0"), or None. A partial one ("8", "7.2")
    can mean a whole line, so a list holding one is not read."""
    items = [i.strip() for i in (range_text or "").split(",") if i.strip()]
    if items and all(re.fullmatch(r"v?\d+\.\d+\.\d+[0-9A-Za-z.+-]*", i) for i in items):
        return items
    return None


_HYPHEN = re.compile(r"^\s*(v?\d[^\s,]*)\s+-\s+(v?\d[^\s,]*)\s*$")


def in_range(version, range_text, ecosystem):
    """True when `version` is in a GitHub vulnerable_version_range. A range of
    alternatives ("a || b", "a; b") holds the pin when any one does; one
    alternative is a hyphen range ("7.0.0 - 7.29.14", both ends held), a bare
    list of whole versions, or clauses (">= 1.0.0, < 1.2.3"). False when it
    misses; None when a part cannot be read and none holds the pin. Each
    alternative is read through _plain."""
    alts = [a for a in re.split(r"\|\||;", range_text or "") if a.strip()]
    if len(alts) > 1:
        results = [in_range(version, a, ecosystem) for a in alts]
        if True in results:
            return True
        return None if None in results else False
    range_text = _plain(range_text)
    h = _HYPHEN.match(range_text or "")
    if h:
        range_text = ">= %s, <= %s" % (h.group(1), h.group(2))
    line = re.fullmatch(r"\s*v?(\d+(?:\.\d+)*)\.[xX*]\s*", range_text or "")
    if line:                                   # a bare "11.0.x": the whole 11.0 line
        head = [int(p) for p in line.group(1).split(".")]
        upper = head[:-1] + [head[-1] + 1]
        range_text = ">= %s, < %s" % (".".join(map(str, head)), ".".join(map(str, upper)))
    have = version_key(version, ecosystem)
    listed = exact_list(range_text)
    if have is not None and listed is not None:
        keys = [version_key(v, ecosystem) for v in listed]
        return None if None in keys else have in keys
    parts = clauses(range_text)
    if have is None or parts is None:
        return None
    for op, text in parts:
        bound = version_key(text, ecosystem)
        if bound is None:
            return None
        ok = {">=": have >= bound, "<=": have <= bound, ">": have > bound,
              "<": have < bound, "=": have == bound}[op]
        if not ok:
            return False
    return True


# -- the network -------------------------------------------------------------------

def http_json(url, token=None, timeout=30, tries=2):
    """GET a JSON document, once more after a timeout or a dropped connection;
    Unreadable on any failure, with the reason."""
    headers = {"User-Agent": "az-core-repo-advisories", "Accept": "application/json"}
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = "Bearer " + token
        headers["Accept"] = "application/vnd.github+json"
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:   # nosec B310 - fixed https hosts only
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            cls = NotFound if e.code == 404 else Unreadable
            raise cls("%s answered %d" % (url.split("?")[0], e.code)) from None
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            if attempt + 1 == tries or isinstance(e, ValueError):
                raise Unreadable("%s: %s" % (url.split("?")[0], type(e).__name__)) from None


def repository(ecosystem, name, get=http_json, version=None):
    """(owner, repo) on GitHub the registry names for a package, or None. PyPI's
    links labelled as the source come first, then the rest; a GitHub path that
    is not a repository (a sponsors or profile page) is passed over. npm's is
    read from the pinned version's own small document, not the package's whole
    history (a few of those run to megabytes and timed out, 2026-11-30)."""
    if ecosystem == "pip":
        data = get("https://pypi.org/pypi/%s/json" % urllib.parse.quote(name))
        info = data.get("info") or {}
        links = sorted((info.get("project_urls") or {}).items(),
                       key=lambda kv: 0 if re.search(r"source|repo|code|github", kv[0], re.I) else 1)
        urls = [u for _, u in links] + [info.get("home_page") or ""]
    else:
        path = urllib.parse.quote(name, safe="@/")
        data = get("https://registry.npmjs.org/%s/%s" % (path, urllib.parse.quote(version))
                   if version else "https://registry.npmjs.org/%s" % path)
        repo = data.get("repository")
        urls = [repo.get("url", "") if isinstance(repo, dict) else (repo or "")]
        urls = ["https://github.com/" + u[len("github:"):] if u.startswith("github:") else u for u in urls]
        urls += ["https://github.com/" + u for u in urls if re.fullmatch(r"[\w.-]+/[\w.-]+", u)]
    for url in urls:
        m = _GITHUB.search(url or "")
        if m and m.group(1).lower() not in _NOT_REPOS:
            return m.group(1), re.sub(r"\.git$", "", m.group(2))
    return None


def repo_advisories(owner, repo, token=None, get=http_json):
    """The repository's published security advisories, every page."""
    out, page = [], 1
    while True:
        batch = get("https://api.github.com/repos/%s/%s/security-advisories?state=published&per_page=100&page=%d"
                    % (owner, repo, page), token)
        out.extend(batch)
        if len(batch) < 100:
            return out
        page += 1


# -- the scan ----------------------------------------------------------------------

def scan(pinned, token=None, get=http_json):
    """pinned: [(ecosystem, name, version)]. Returns (findings, gaps): each
    finding a dict naming the pin and the advisory; each gap a sentence."""
    findings, gaps, repos, advisories = [], [], {}, {}
    for ecosystem, name, version in sorted(pinned):
        key = (ecosystem, name)
        if key not in repos:
            try:
                repos[key] = repository(ecosystem, name, get, version)
            except NotFound:
                repos[key] = None   # the registry has no such package: a gap below
        where = repos[key]
        if where is None:
            gaps.append("%s %s: its registry names no GitHub repository" % (ecosystem, name))
            continue
        if where not in advisories:
            try:
                advisories[where] = repo_advisories(where[0], where[1], token, get)
            except NotFound:
                advisories[where] = None
        if advisories[where] is None:
            gaps.append("%s %s: the repository its registry names, %s/%s, was not found"
                        % (ecosystem, name, where[0], where[1]))
            continue
        for adv in advisories[where]:
            if adv.get("withdrawn_at") or adv.get("state", "published") != "published":
                continue
            for vuln in adv.get("vulnerabilities") or []:
                pkg = vuln.get("package") or {}
                if pkg.get("ecosystem") != ecosystem or normalize(pkg.get("name") or "", ecosystem) != normalize(name, ecosystem):
                    continue
                hit = in_range(version, vuln.get("vulnerable_version_range") or "", ecosystem)
                if hit and open_ended_past_fix(version, vuln.get("vulnerable_version_range"),
                                               vuln.get("patched_versions"), ecosystem):
                    gaps.append("%s %s==%s: %s's range %r has no upper bound, and the pin is past its fix %s"
                                % (ecosystem, name, version, adv.get("ghsa_id"),
                                   vuln.get("vulnerable_version_range"), vuln.get("patched_versions")))
                    continue
                if hit is None:
                    gaps.append("%s %s==%s: %s's range %r could not be read" % (
                        ecosystem, name, version, adv.get("ghsa_id"), vuln.get("vulnerable_version_range")))
                elif hit:
                    findings.append({
                        "ecosystem": ecosystem, "package": name, "version": version,
                        "advisory": adv.get("ghsa_id"), "severity": adv.get("severity"),
                        "published": (adv.get("published_at") or "")[:10],
                        "range": vuln.get("vulnerable_version_range"),
                        "fixed": vuln.get("patched_versions") or "",
                        "url": adv.get("html_url") or "https://github.com/%s/%s/security/advisories/%s" % (
                            where[0], where[1], adv.get("ghsa_id")),
                    })
    return findings, gaps


def main(argv=None, get=http_json):
    p = argparse.ArgumentParser(description="Each pinned package's own repository advisories.")
    p.add_argument("--requirements", action="append", default=[], help="a requirements file (repeatable)")
    p.add_argument("--package-lock", action="append", default=[], help="a package-lock.json (repeatable)")
    p.add_argument("--installed", action="store_true",
                   help="every Python package installed here, the transitive tree included")
    p.add_argument("--accept", action="append", default=[], metavar="GHSA=reason",
                   help="an advisory accepted, with the reason (repeatable)")
    p.add_argument("--accept-file", action="append", default=[], metavar="PATH",
                   help="a file of GHSA-xxxx-xxxx-xxxx=reason lines, # for comments (repeatable)")
    p.add_argument("--json", action="store_true", help="the result as JSON")
    a = p.parse_args(argv)
    try:
        # An advisory's text can hold any character; a console that cannot show
        # one prints a stand-in rather than stopping the report (a Windows
        # console met a U+2264 in a range, 2026-11-30).
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    accepted = {}
    for path in a.accept_file:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    a.accept.append(line)
    for item in a.accept:
        ghsa, _, reason = item.partition("=")
        if not ghsa.startswith("GHSA-") or not reason.strip():
            p.error("--accept takes GHSA-xxxx-xxxx-xxxx=reason, with the reason")
        accepted[ghsa] = reason.strip()
    pinned = []
    for path in a.requirements:
        with open(path, encoding="utf-8") as f:
            pinned += [("pip", n, v) for n, v in requirement_pins(f.read()).items()]
    if a.installed:
        have = {n for e, n, _ in pinned if e == "pip"}
        pinned += [("pip", n, v) for n, v in installed_pins().items() if n not in have]
    for path in a.package_lock:
        with open(path, encoding="utf-8") as f:
            pinned += [("npm", n, v) for n, vs in lock_pins(json.load(f)).items() for v in sorted(vs)]
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    try:
        findings, gaps = scan(pinned, token, get)
    except Unreadable as e:
        print("repo_advisories: could not read %s; a scan that read nothing must not pass" % e, file=sys.stderr)
        return 2
    held = [f for f in findings if f["advisory"] not in accepted]
    matched = {f["advisory"] for f in findings}
    stale = sorted(set(accepted) - matched)
    if a.json:
        print(json.dumps({"pins": len(pinned), "findings": findings, "accepted": accepted,
                          "stale_acceptances": stale, "gaps": gaps}, indent=1))
    else:
        print("repo_advisories: %d pins read, %d in a published range (%d accepted), %d gap(s)"
              % (len(pinned), len(findings), len(findings) - len(held), len(gaps)))
        for f in findings:
            tag = "ACCEPTED (%s)" % accepted[f["advisory"]] if f["advisory"] in accepted else "IN RANGE"
            print("  %s %s %s==%s %s (%s, %s): %s; fixed %s  %s" % (
                tag, f["ecosystem"], f["package"], f["version"], f["advisory"], f["severity"],
                f["published"], f["range"], f["fixed"] or "nowhere yet", f["url"]))
        for ghsa in stale:
            print("  NO LONGER APPLIES: %s is accepted but holds no pin; take its --accept out" % ghsa)
        for g in gaps:
            print("  gap: " + g)
    return 1 if held else 0


if __name__ == "__main__":
    sys.exit(main())
