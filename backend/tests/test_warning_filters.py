"""The suite's one warning filter (conftest.py's pytest_configure) is narrow.

chromadb's own `model_fields` read is quiet; the same pydantic deprecation from
any other module, the app's or another chromadb module's, still prints, so a new
warning stands out instead of drowning in thousands of lines of the old one.
"""
import warnings

from pydantic.warnings import PydanticDeprecatedSince211


def _printed(module: str) -> int:
    """How many warnings a PydanticDeprecatedSince211 from `module` leaves under
    the filters this test runs with (the suite's own, applied by pytest)."""
    with warnings.catch_warnings(record=True) as seen:
        warnings.warn_explicit(
            "Accessing the 'model_fields' attribute on the instance is deprecated.",
            PydanticDeprecatedSince211, "types.py", 144, module=module, registry={},
        )
    return len(seen)


def test_chromadbs_own_read_is_quiet():
    assert _printed("chromadb.types") == 0


def test_the_same_warning_from_the_app_still_prints():
    assert _printed("app.main") == 1


def test_the_filter_is_anchored_to_that_one_module():
    assert _printed("chromadb.types_extra") == 1
    assert _printed("chromadb.api.types") == 1
