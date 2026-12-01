"""az_core.repo_advisories: each pinned package's own repository advisories
(2026-11-30, az_core 1.7.0). No network: a fake getter stands in for PyPI,
npm and GitHub.

FIX (each fails where the module is missing):
  - a pin inside a repository advisory's range is a finding and fails the
    command; outside it, nothing (bounds read as GitHub writes them: >= holds
    its version, < does not); FastAPI's real ranges and 0.162.7, our pin until
    11-24, are the worked case
  - an accepted advisory does not fail, and says it is accepted; an accepted
    advisory that holds no pin any more is named
  - a registry or a repository that cannot be read fails the command apart
    (exit 2): a scan that read nothing must not pass
  - the npm tree read is the production tree: dev entries and the root are left out
  - pip names compare as PEP 503 does; withdrawn advisories and other packages'
    entries in the same advisory are left out
CONTROL:
  - a package whose registry names no repository is a gap, listed, not a failure
  - a range it cannot read is a gap, not a pass and not a failure
"""
import io
import json
from contextlib import redirect_stdout, redirect_stderr

import pytest

from az_core import repo_advisories as ra

FASTAPI_ADVISORY = {
    "ghsa_id": "GHSA-f56c-v883-vx8r", "severity": "high", "state": "published",
    "published_at": "2026-11-17T20:24:47Z", "withdrawn_at": None,
    "vulnerabilities": [
        {"package": {"ecosystem": "pip", "name": "fastapi"},
         "vulnerable_version_range": ">= 0.123.2, < 0.157.0", "patched_versions": "0.163.2"},
        {"package": {"ecosystem": "pip", "name": "fastapi"},
         "vulnerable_version_range": ">= 0.157.0, < 0.163.2", "patched_versions": "0.163.2"},
    ],
}


def fake(registry=None, advisories=None, broken=()):
    """A getter: registry {url-fragment: json}, advisories {owner/repo: [..]}."""
    registry = registry or {}
    advisories = advisories or {}

    def get(url, token=None):
        for part in broken:
            if part in url:
                raise ra.Unreadable(url + " answered 403")
        if url.startswith("https://api.github.com/repos/"):
            owner_repo = "/".join(url.split("/repos/", 1)[1].split("/")[:2])
            page = int(url.rsplit("page=", 1)[1])
            return advisories.get(owner_repo, []) if page == 1 else []
        for frag, body in registry.items():
            if frag in url:
                return body
        return {"info": {}}
    return get


PYPI_FASTAPI = {"/pypi/fastapi/json": {"info": {"project_urls": {"Repository": "https://github.com/fastapi/fastapi"}}}}


def run(argv, get):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = ra.main(argv, get=get)
    return code, out.getvalue(), err.getvalue()


def test_fastapis_real_ranges_hold_our_old_pin_and_not_the_fixed_one():
    get = fake(PYPI_FASTAPI, {"fastapi/fastapi": [FASTAPI_ADVISORY]})
    found, gaps = ra.scan([("pip", "fastapi", "0.162.7")], get=get)
    assert [f["advisory"] for f in found] == ["GHSA-f56c-v883-vx8r"] and gaps == []
    assert found[0]["fixed"] == "0.163.2" and found[0]["range"] == ">= 0.157.0, < 0.163.2"
    assert ra.scan([("pip", "fastapi", "0.163.2")], get=get) == ([], [])
    assert ra.scan([("pip", "fastapi", "0.123.1")], get=get) == ([], [])


def test_the_bounds_read_as_github_writes_them():
    assert ra.in_range("1.0.0", ">= 1.0.0, < 1.2.3", "pip") is True
    assert ra.in_range("1.2.3", ">= 1.0.0, < 1.2.3", "pip") is False
    assert ra.in_range("1.2.3", "<= 1.2.3", "npm") is True
    assert ra.in_range("1.2.4", "<= 1.2.3", "npm") is False
    assert ra.in_range("2.0.0", "= 2.0.0", "pip") is True and ra.in_range("2.0.1", "= 2.0.0", "pip") is False
    assert ra.in_range("1.10.0", "< 1.9.0", "pip") is False      # numeric, not text, comparison


def test_prereleases_sort_before_their_release():
    assert ra.in_range("2.14.0rc1", "< 2.14.0", "pip") is True
    assert ra.in_range("2.14.0.post1", "< 2.14.0", "pip") is False
    # A canary of 19.3.0 is below 19.3.0, so a range that ends there holds it
    # (the radar's React case: Next bundled a 19.3.0 canary from before the fix).
    assert ra.in_range("19.3.0-canary-2026-10-02", ">= 19.0.0, < 19.3.0", "npm") is True
    assert ra.in_range("19.3.0", ">= 19.0.0, < 19.3.0", "npm") is False
    assert ra.in_range("19.3.0-canary-2026-10-02", "< 19.2.0", "npm") is False


def test_a_finding_fails_the_command_and_an_acceptance_does_not(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text("fastapi==0.162.7\nrequests==2.32.4\n", encoding="utf-8")
    get = fake(PYPI_FASTAPI, {"fastapi/fastapi": [FASTAPI_ADVISORY]})
    code, out, _ = run(["--requirements", str(req)], get)
    assert code == 1 and "IN RANGE pip fastapi==0.162.7 GHSA-f56c-v883-vx8r" in out
    code, out, _ = run(["--requirements", str(req), "--accept", "GHSA-f56c-v883-vx8r=no route parses parameters"], get)
    assert code == 0 and "ACCEPTED (no route parses parameters)" in out


def test_an_acceptance_that_holds_no_pin_is_named(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text("fastapi==0.163.2\n", encoding="utf-8")
    get = fake(PYPI_FASTAPI, {"fastapi/fastapi": [FASTAPI_ADVISORY]})
    code, out, _ = run(["--requirements", str(req), "--accept", "GHSA-f56c-v883-vx8r=old reason"], get)
    assert code == 0 and "NO LONGER APPLIES: GHSA-f56c-v883-vx8r" in out


def test_an_accept_file_carries_its_reasons_and_its_comments(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text("fastapi==0.162.7\n", encoding="utf-8")
    acc = tmp_path / "accepted.txt"
    acc.write_text("# why each one is accepted\n\nGHSA-f56c-v883-vx8r=no route parses parameters\n", encoding="utf-8")
    get = fake(PYPI_FASTAPI, {"fastapi/fastapi": [FASTAPI_ADVISORY]})
    code, out, _ = run(["--requirements", str(req), "--accept-file", str(acc)], get)
    assert code == 0 and "ACCEPTED (no route parses parameters)" in out
    acc.write_text("GHSA-f56c-v883-vx8r\n", encoding="utf-8")       # no reason: refused
    with pytest.raises(SystemExit):
        run(["--requirements", str(req), "--accept-file", str(acc)], get)


def test_installed_pins_read_this_environment():
    found = ra.installed_pins()
    assert "pytest" in found and found["pytest"][0].isdigit()


def test_installed_pins_leave_this_package_out():
    """Its PyPI name is not the fleet's: a stranger's repository must never
    stand in for it. Control: it is installed here, so the leaving out is real."""
    from importlib import metadata
    assert metadata.version("az-core")
    assert "az-core" not in ra.installed_pins()


def test_an_acceptance_needs_its_reason(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text("fastapi==0.163.2\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        run(["--requirements", str(req), "--accept", "GHSA-f56c-v883-vx8r"], fake())


def test_a_repository_that_cannot_be_read_fails_apart(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text("fastapi==0.163.2\n", encoding="utf-8")
    get = fake(PYPI_FASTAPI, {}, broken=("api.github.com",))
    code, out, err = run(["--requirements", str(req)], get)
    assert code == 2 and "a scan that read nothing must not pass" in err


def test_the_npm_tree_read_is_the_production_tree(tmp_path):
    lock = {"lockfileVersion": 3, "packages": {
        "": {"name": "frontend", "version": "1.0.0"},
        "node_modules/react": {"version": "18.3.1"},
        "node_modules/ws": {"version": "8.21.3", "dev": True},
        "node_modules/vite/node_modules/esbuild": {"version": "0.25.0", "dev": True},
        "node_modules/a/node_modules/react": {"version": "18.2.0"},
        "node_modules/linked": {"link": True, "resolved": "../x"},
    }}
    assert ra.lock_pins(lock) == {"react": {"18.3.1", "18.2.0"}}


def test_an_npm_pin_in_range_is_found(tmp_path):
    lock = tmp_path / "package-lock.json"
    lock.write_text(json.dumps({"lockfileVersion": 3, "packages": {
        "": {"name": "x"}, "node_modules/ws": {"version": "8.21.3"}}}), encoding="utf-8")
    get = fake({"registry.npmjs.org/ws": {"repository": {"type": "git", "url": "git+https://github.com/websockets/ws.git"}}},
               {"websockets/ws": [{"ghsa_id": "GHSA-37g9-w4hg-h9qr", "severity": "high", "state": "published",
                                   "published_at": "2026-11-12T00:00:00Z", "vulnerabilities": [
                                       {"package": {"ecosystem": "npm", "name": "ws"},
                                        "vulnerable_version_range": ">= 8.0.0, < 8.23.0",
                                        "patched_versions": "8.23.0"}]}]})
    code, out, _ = run(["--package-lock", str(lock)], get)
    assert code == 1 and "npm ws==8.21.3 GHSA-37g9-w4hg-h9qr" in out


def test_pip_names_compare_as_pep_503_and_other_packages_and_withdrawn_ones_are_left_out():
    adv = [
        {"ghsa_id": "GHSA-aaaa-aaaa-aaaa", "state": "published", "vulnerabilities": [
            {"package": {"ecosystem": "pip", "name": "Typing_Extensions"}, "vulnerable_version_range": "< 9.0"},
            {"package": {"ecosystem": "pip", "name": "other-package"}, "vulnerable_version_range": "< 9.0"}]},
        {"ghsa_id": "GHSA-bbbb-bbbb-bbbb", "state": "published", "withdrawn_at": "2026-11-01T00:00:00Z",
         "vulnerabilities": [{"package": {"ecosystem": "pip", "name": "typing-extensions"},
                              "vulnerable_version_range": "< 9.0"}]},
    ]
    get = fake({"/pypi/typing-extensions/json": {"info": {"project_urls": {"Source": "https://github.com/python/typing_extensions"}}}},
               {"python/typing_extensions": adv})
    found, _ = ra.scan([("pip", "typing-extensions", "4.12.2")], get=get)
    assert [f["advisory"] for f in found] == ["GHSA-aaaa-aaaa-aaaa"]


def test_control_no_repository_is_a_gap_not_a_failure(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text("someprivatething==1.0\n", encoding="utf-8")
    code, out, _ = run(["--requirements", str(req)], fake())
    assert code == 0 and "gap: pip someprivatething: its registry names no GitHub repository" in out


def test_control_an_unreadable_range_is_a_gap(tmp_path):
    get = fake(PYPI_FASTAPI, {"fastapi/fastapi": [{"ghsa_id": "GHSA-cccc-cccc-cccc", "state": "published",
                                                   "vulnerabilities": [{"package": {"ecosystem": "pip", "name": "fastapi"},
                                                                        "vulnerable_version_range": "~> 1.0"}]}]})
    found, gaps = ra.scan([("pip", "fastapi", "0.163.2")], get=get)
    assert found == [] and len(gaps) == 1 and "could not be read" in gaps[0]


def test_a_sponsors_link_is_not_the_repository_and_the_source_link_wins():
    """pydantic's PyPI page names github.com/sponsors/<who> (read 2026-11-30);
    taken for the repository it asked a path that is not one, and the scan
    failed on a 404."""
    info = {"info": {"project_urls": {"Funding": "https://github.com/sponsors/samuelcolvin",
                                      "Source": "https://github.com/pydantic/pydantic"}}}
    assert ra.repository("pip", "pydantic", lambda u, t=None: info) == ("pydantic", "pydantic")
    only_funding = {"info": {"project_urls": {"Funding": "https://github.com/sponsors/someone"}}}
    assert ra.repository("pip", "x", lambda u, t=None: only_funding) is None


def test_control_a_repository_that_is_not_there_is_a_gap_and_a_rate_limit_still_fails(tmp_path):
    def get(url, token=None):
        if "/pypi/" in url:
            return {"info": {"project_urls": {"Source": "https://github.com/gone/away"}}}
        raise ra.NotFound(url + " answered 404")
    found, gaps = ra.scan([("pip", "gone", "1.0")], get=get)
    assert found == [] and gaps == ["pip gone: the repository its registry names, gone/away, was not found"]
    req = tmp_path / "requirements.txt"
    req.write_text("fastapi==0.163.2\n", encoding="utf-8")
    code, _, err = run(["--requirements", str(req)], fake(PYPI_FASTAPI, broken=("api.github.com",)))
    assert code == 2 and "answered 403" in err


def test_ranges_as_maintainers_write_them():
    """Read on the core's pins 2026-11-30: clauses split by a space
    (prismjs's ">=1.1.0 <1.21.0") are read; a bare list of partial versions
    (highlight.js's "7.2, 7.3, 8, 9, 10") is a gap."""
    assert ra.in_range("1.20.0", ">=1.1.0 <1.21.0", "npm") is True
    assert ra.in_range("1.30.0", ">=1.1.0 <1.21.0", "npm") is False
    assert ra.in_range("10.7.3", "7.2, 7.3, 8, 9, 10", "npm") is None
    # "*" and "all" are every version (ecdsa's, a pydantic v1 advisory's); the
    # sign for at most is <= (Pillow's); "0.15.0 and earlier" is <= 0.15.0 (h11's).
    assert ra.in_range("0.19.2", "*", "pip") is True
    assert ra.in_range("2.10.4", "all", "pip") is True
    assert ra.in_range("13.0.0", chr(0x2264) + " 12.2.0", "pip") is False
    assert ra.in_range("12.2.0", chr(0x2264) + " 12.2.0", "pip") is True
    assert ra.in_range("0.16.0", "0.15.0 and earlier", "pip") is False
    assert ra.in_range("0.14.0", "0.15.0 and earlier", "pip") is True
    # A bare list of whole versions is a list of exact versions (debug's
    # "4.4.2", mdast-util-to-hast's "13.0.0, ..., 13.2.0").
    assert ra.in_range("4.4.2", "4.4.2", "npm") is True and ra.in_range("4.4.3", "4.4.2", "npm") is False
    assert ra.in_range("13.2.1", "13.0.0, 13.0.1, 13.2.0", "npm") is False
    assert ra.in_range("13.0.1", "13.0.0, 13.0.1, 13.2.0", "npm") is True
    # A trailing .x is a whole line (apscheduler's ">=3.0.0, <=3.11.x").
    assert ra.in_range("3.10.4", ">=3.0.0, <=3.11.x", "pip") is True
    assert ra.in_range("3.11.9", ">=3.0.0, <=3.11.x", "pip") is True
    assert ra.in_range("3.12.0", ">=3.0.0, <=3.11.x", "pip") is False
    # Alternatives and hyphen ranges, as npm advisories write them (undici's,
    # glob's, babel's, read 2026-11-30).
    assert ra.in_range("6.29.1", "< 6.28.1; 7.0.0 < 7.29.1; 8.0.0 < 8.10.2", "npm") is None
    assert ra.in_range("6.20.0", ">= 6.0.0 < 6.24.0; 7.0.0 < 7.24.0", "npm") is True
    assert ra.in_range("6.29.1", ">= 6.0.0 < 6.24.0; >= 7.0.0 < 7.24.0", "npm") is False
    assert ra.in_range("10.3.0", ">=10.2.0 <10.5.0 || 11.0.x", "npm") is True
    assert ra.in_range("13.0.6", ">=10.2.0 <10.5.0 || 11.0.x", "npm") is False
    assert ra.in_range("7.29.7", "7.0.0 - 7.29.14", "npm") is True
    assert ra.in_range("7.29.15", "7.0.0 - 7.29.14", "npm") is False
    assert ra.in_range("7.29.7", "<7.26.10, 8.0.0-alpha.0 - 8.0.0-alpha.16", "npm") is None


def test_an_open_ended_range_past_its_own_fix_is_a_gap_not_a_finding():
    """starlette's GHSA-v5gw-mw7f-84px reads ">=0.13.5" with the fix 0.27.0:
    the data left the upper bound out, and 1.10.0 is long past the fix."""
    adv = [{"ghsa_id": "GHSA-v5gw-mw7f-84px", "state": "published", "vulnerabilities": [
        {"package": {"ecosystem": "pip", "name": "starlette"},
         "vulnerable_version_range": ">=0.13.5", "patched_versions": "0.27.0"}]}]
    get = fake({"/pypi/starlette/json": {"info": {"project_urls": {"Source": "https://github.com/Kludex/starlette"}}}},
               {"Kludex/starlette": adv})
    found, gaps = ra.scan([("pip", "starlette", "1.10.0")], get=get)
    assert found == [] and len(gaps) == 1 and "no upper bound" in gaps[0]
    found, _ = ra.scan([("pip", "starlette", "0.20.0")], get=get)     # below the fix: a finding
    assert [f["advisory"] for f in found] == ["GHSA-v5gw-mw7f-84px"]


def test_every_version_is_a_finding_with_no_fix_and_a_gap_past_one():
    """ecdsa's GHSA-wj6h-64fc-37mp reads "*" and has no fix: every pin is in
    it. pydantic's GHSA-5jqp-qgf6-3pvh reads "all", fixed in v1.8.2, v1.7.4 and
    v1.6.2: a 2.x pin is past every fix, so the open range is a gap."""
    def one(eco_name, repo, ghsa, rng, fixed):
        return fake({"/pypi/%s/json" % eco_name: {"info": {"project_urls": {"Source": "https://github.com/" + repo}}}},
                    {repo: [{"ghsa_id": ghsa, "state": "published", "vulnerabilities": [
                        {"package": {"ecosystem": "pip", "name": eco_name},
                         "vulnerable_version_range": rng, "patched_versions": fixed}]}]})
    found, gaps = ra.scan([("pip", "ecdsa", "0.19.2")],
                          get=one("ecdsa", "tlsfuzzer/python-ecdsa", "GHSA-wj6h-64fc-37mp", "*", ""))
    assert [f["advisory"] for f in found] == ["GHSA-wj6h-64fc-37mp"] and gaps == []
    found, gaps = ra.scan([("pip", "pydantic", "2.10.4")],
                          get=one("pydantic", "pydantic/pydantic", "GHSA-5jqp-qgf6-3pvh", "all", "v1.8.2,v1.7.4,v1.6.2"))
    assert found == [] and len(gaps) == 1 and "no upper bound" in gaps[0]
    found, _ = ra.scan([("pip", "pydantic", "1.8.1")],                # below the fix: a finding
                       get=one("pydantic", "pydantic/pydantic", "GHSA-5jqp-qgf6-3pvh", "all", "v1.8.2,v1.7.4,v1.6.2"))
    assert [f["advisory"] for f in found] == ["GHSA-5jqp-qgf6-3pvh"]


def test_registry_urls_map_to_their_repository():
    assert ra.repository("npm", "x", lambda u, t=None: {"repository": "github:owner/repo"}) == ("owner", "repo")
    assert ra.repository("npm", "x", lambda u, t=None: {"repository": "owner/repo"}) == ("owner", "repo")
    assert ra.repository("npm", "x", lambda u, t=None: {"repository": {"url": "git@github.com:o/r.git"}}) == ("o", "r")
    assert ra.repository("pip", "x", lambda u, t=None: {"info": {"home_page": "https://example.org"}}) is None
