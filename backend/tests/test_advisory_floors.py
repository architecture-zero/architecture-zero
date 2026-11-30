"""Version floors for advisories the dependency scan cannot see, held here.

pip-audit reads the global advisory database. Some projects publish an
advisory only in their own GitHub repository (a repository advisory); it never
reaches that database or OSV, so a scan of these pins passes while a pin sits
in the affected range.

The floors are the az_core package's (az_core.advisory_floors, one table for
every surface since az_core 1.1.0, 2026-11-29; until then this file carried
it, one copy on each surface). A floor raised there reaches this surface with
its next az_core bump. These two run it against this surface: the pins it
ships, and the packages the image its suite runs in installed. One text on
every surface that carries it.
"""
import pathlib

from az_core import advisory_floors

REQUIREMENTS = pathlib.Path(__file__).resolve().parents[1] / "requirements.txt"


def test_pins_meet_advisory_floors():
    assert advisory_floors.problems(REQUIREMENTS.read_text(encoding="utf-8")) == []


def test_installed_packages_meet_their_floors():
    # The pin is what ships; this proves the image the suite runs in took it.
    assert advisory_floors.installed_problems() == []
