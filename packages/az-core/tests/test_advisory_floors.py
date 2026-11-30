"""az_core.advisory_floors: the table every surface checks its pins against.

Each surface's backend/tests/test_advisory_floors.py runs problems() on its
own requirements.txt and installed_problems() in the image its suite runs in;
these pin what the two report, on made-up requirements and floors.

FIX (each fails where the module is missing or wrong):
  - a pin at or above its floor is no problem; one below it is named, with
    the advisory
  - a package with a floor and no == pin is a problem: a range can resolve
    below the floor
  - extras and trailing markers do not hide a pin
  - an installed package below its floor, or not installed, is named
CONTROL:
  - the shipped table's every floor names an advisory and parses as a version
"""
from az_core import advisory_floors as af

FLOOR = {"fastapi": ("0.163.2", "GHSA-f56c-v883-vx8r")}


def test_a_pin_at_or_above_its_floor_is_no_problem():
    assert af.problems("fastapi==0.163.2\n", FLOOR) == []
    assert af.problems("fastapi==0.170.0\n", FLOOR) == []


def test_a_pin_below_its_floor_is_named_with_its_advisory():
    (problem,) = af.problems("fastapi==0.163.1\n", FLOOR)
    assert "fastapi==0.163.1" in problem and "0.163.2" in problem
    assert "GHSA-f56c-v883-vx8r" in problem


def test_a_package_with_a_floor_and_no_exact_pin_is_a_problem():
    (problem,) = af.problems("fastapi>=0.100\nuvicorn==0.40.0\n", FLOOR)
    assert "fastapi is not pinned with ==" in problem


def test_extras_and_markers_do_not_hide_a_pin():
    text = "# a comment\nFastAPI[standard]==0.150.0 ; python_version >= '3.11'\n"
    assert af.pins(text) == {"fastapi": "0.150.0"}
    (problem,) = af.problems(text, FLOOR)
    assert "below 0.163.2" in problem


def test_versions_compare_by_number_not_by_text():
    assert af.version("0.163.10") > af.version("0.163.9")
    assert af.version("1.0") < af.version("1.0.1")


def test_an_installed_package_below_its_floor_or_missing_is_named():
    assert af.installed_problems({"pytest": ("0.0.1", "X")}) == []
    (low,) = af.installed_problems({"pytest": ("9999.0.0", "GHSA-test")})
    assert "installed pytest" in low and "GHSA-test" in low
    (gone,) = af.installed_problems({"no-such-package-az-core": ("1.0.0", "GHSA-test")})
    assert "not installed" in gone


def test_control_the_shipped_table_is_well_formed():
    assert af.FLOORS
    for package, (floor, advisory) in af.FLOORS.items():
        assert package == package.lower()
        assert len(af.version(floor)) == 3
        assert advisory.startswith(("GHSA-", "CVE-", "PYSEC-"))
