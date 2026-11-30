"""Version floors for advisories the dependency scan cannot see.

pip-audit reads the global advisory database. Some projects publish an
advisory only in their own GitHub repository (a repository advisory); it never
reaches that database or OSV, so a scan of these pins passes while a pin sits
in the affected range. Each floor below names its advisory.

WHERE IT LIVES (2026-11-29). The table was the top of
backend/tests/test_advisory_floors.py, one copy on every Architecture Zero
surface; since az_core 1.1.0 it is here, and each surface's test runs it
against that surface's own requirements.txt and the packages its image
installed. A floor raised here reaches a surface with that surface's next az_core
bump: raise it in a release, then bump every surface in the same sitting (the
fleet's rule for a security fix).

- fastapi GHSA-f56c-v883-vx8r (high, published 2026-11-17): denial of service
  through quadratic processing of repeated query, header and form parameters,
  on every route that takes them. Fixed in 0.163.2.
"""
import re

FLOORS = {
    # package: (lowest safe version, advisory)
    "fastapi": ("0.163.2", "GHSA-f56c-v883-vx8r"),
}

_PIN = re.compile(r"^\s*([A-Za-z0-9_.-]+)(\[[^\]]*\])?==([0-9][^\s;#]*)")


def version(text):
    """The first three numbers of a version, for comparing: '0.163.2' -> (0, 163, 2)."""
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


def pins(requirements_text):
    """{package: version} for every `name==version` line (extras allowed), the
    name lowercased."""
    found = {}
    for line in requirements_text.splitlines():
        m = _PIN.match(line)
        if m:
            found[m.group(1).lower()] = m.group(3)
    return found


def problems(requirements_text, floors=None):
    """Every floor a requirements file misses, one sentence each; [] when every
    floor is met. A package with a floor and no `==` pin is a miss: a range
    can resolve below the floor."""
    floors = FLOORS if floors is None else floors
    found = pins(requirements_text)
    out = []
    for package, (floor, advisory) in sorted(floors.items()):
        if package not in found:
            out.append("%s is not pinned with == (its floor is %s, %s)" % (package, floor, advisory))
        elif version(found[package]) < version(floor):
            out.append("%s==%s is below %s (%s)" % (package, found[package], floor, advisory))
    return out


def installed_problems(floors=None):
    """Every floor the installed packages miss, one sentence each; [] when every
    floor is met. The pin is what ships; this proves the environment it runs in
    took it. A package with a floor that is not installed is a miss."""
    from importlib import metadata
    floors = FLOORS if floors is None else floors
    out = []
    for package, (floor, advisory) in sorted(floors.items()):
        try:
            have = metadata.version(package)
        except metadata.PackageNotFoundError:
            out.append("%s is not installed (its floor is %s, %s)" % (package, floor, advisory))
            continue
        if version(have) < version(floor):
            out.append("installed %s %s is below %s (%s)" % (package, have, floor, advisory))
    return out
