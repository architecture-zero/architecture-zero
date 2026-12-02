"""The embedder stamp (az_core.embedder_stamp, 2026-12-01): which embedder
made a collection's vectors, and what differs when another one asks.

Pure: no database, no server. FIX: every test here fails on the code before
it, where the module does not exist."""

import math
import random

import pytest

from az_core import embedder_stamp as es


def _vec(seed, width=768):
    rng = random.Random(seed)
    return [rng.uniform(-1, 1) for _ in range(width)]


def _nudged(vec, scale, seed=99):
    rng = random.Random(seed)
    return [x + rng.uniform(-scale, scale) for x in vec]


def test_the_probe_is_mixed_case_with_digits_so_a_lowercasing_engine_shows():
    """Ollama 0.30.0 began lowercasing nomic-embed-text's input; only text
    that was not lowercase already moved. A lowercase probe could not see it."""
    p = es.PROBE_TEXT
    assert p != p.lower() and p != p.upper()
    assert any(c.isdigit() for c in p)
    assert p.isascii()


def test_a_stamp_holds_the_model_version_mode_width_and_probe():
    s = es.make("nomic-embed-text:latest", " 0.40.19 ", "none", _vec(1))
    assert s["format"] == 1
    assert s["model"] == "nomic-embed-text"          # ":latest" is the same model
    assert s["server_version"] == "0.40.19"
    assert s["prefix_mode"] == "none"
    assert s["dimension"] == 768 and len(s["probe"]) == 768
    assert len(s["probe_sha256"]) == 64
    assert s["stamped_at"].endswith("Z")
    assert es.check(s) is s
    assert es.label(s) == "nomic-embed-text@0.40.19/none"


def test_a_server_that_reports_no_version_is_unknown_not_an_error():
    s = es.make("m", None, "nomic", _vec(2))
    assert s["server_version"] is None
    assert es.label(s) == "m@unknown/nomic"


def test_the_fingerprint_ignores_length_so_both_ollama_endpoints_agree():
    """/api/embed answers unit vectors, /api/embeddings does not: one model,
    one fingerprint."""
    v = _vec(3)
    assert es.probe_sha256(v) == es.probe_sha256([3.5 * x for x in v])
    assert es.probe_sha256([0.0, -0.0, 1.0]) == es.probe_sha256([0.0, 0.0, 1.0])
    assert es.probe_sha256(v) != es.probe_sha256(_vec(4))


@pytest.mark.parametrize("bad", [[], [1.0, float("nan")], [1.0, float("inf")], ["1"],
                                 [True, 1.0], "abc", None])
def test_a_probe_that_is_not_finite_numbers_is_refused(bad):
    with pytest.raises(ValueError):
        es.make("m", "1", "none", bad)


def test_prefixes_are_nomics_task_prefixes_and_none_is_the_text_itself():
    assert es.prefixed("Hello", "none", "document") == "Hello"
    assert es.prefixed("Hello", "none", "query") == "Hello"
    assert es.prefixed("Hello", "nomic", "document") == "search_document: Hello"
    assert es.prefixed("Hello", "nomic", "query") == "search_query: Hello"
    with pytest.raises(ValueError):
        es.prefixed("x", "e5", "query")
    with pytest.raises(ValueError):
        es.prefixed("x", "none", "passage")


def test_the_same_embedder_has_no_differences():
    a = es.make("nomic-embed-text", "0.40.19", "none", _vec(5))
    b = es.make("nomic-embed-text", "0.40.19", "none", _vec(5))
    assert es.differences(a, b) == []


def test_a_cpu_and_a_gpu_of_one_version_agree_within_the_seam():
    """The decided plan embeds documents on a GPU node and queries on the
    serving CPU: the same model and version, not bit for bit. A probe that
    moved by that much is the same embedder."""
    v = _vec(6)
    a = es.make("nomic-embed-text", "0.40.19", "none", v)
    b = es.make("nomic-embed-text", "0.40.19", "none", _nudged(v, 1e-4))
    assert a["probe_sha256"] != b["probe_sha256"]
    assert es.probe_cosine(a, b) > 0.99999
    assert es.differences(a, b) == []


def test_each_field_that_differs_is_named_with_both_values():
    a = es.make("nomic-embed-text", "0.22.1", "none", _vec(7))
    b = es.make("mxbai-embed-large", "0.40.19", "nomic", _vec(8, width=1024))
    diff = es.differences(a, b)
    assert "model nomic-embed-text != mxbai-embed-large" in diff
    assert "server_version 0.22.1 != 0.40.19" in diff
    assert "prefix_mode none != nomic" in diff
    assert "dimension 768 != 1024" in diff
    # The widths differ, so the probes compare at cosine 0.
    assert any(d.startswith("probe cosine 0.000000 <") for d in diff)


def test_a_probe_that_moved_is_named_by_its_cosine_and_never_its_numbers():
    """Same model, same reported version, different vectors (the lowercasing
    change, a re-quantized model): the probe names it."""
    a = es.make("nomic-embed-text", "0.40.19", "none", _vec(9))
    b = es.make("nomic-embed-text", "0.40.19", "none", _nudged(_vec(9), 0.5))
    diff = es.differences(a, b)
    assert len(diff) == 1 and diff[0].startswith("probe cosine ")
    assert "[" not in diff[0] and len(diff[0]) < 60
    assert es.differences(a, b, min_cosine=0.5) == []


def test_a_version_known_on_one_side_only_is_a_difference():
    a = es.make("m", "0.40.19", "none", _vec(10))
    b = es.make("m", None, "none", _vec(10))
    assert es.differences(a, b) == ["server_version 0.40.19 != unknown"]


@pytest.mark.parametrize("change", [
    lambda s: s.update(format=2),
    lambda s: s.update(model=""),
    lambda s: s.update(prefix_mode="e5"),
    lambda s: s.update(server_version=5),
    lambda s: s.update(dimension=0),
    lambda s: s.update(dimension=True),
    lambda s: s.update(probe_sha256="xyz"),
    lambda s: s.update(probe=[0.1] * 3),
    lambda s: s.pop("probe"),
])
def test_a_stamp_of_another_shape_is_refused(change):
    s = es.make("m", "1", "none", _vec(11, width=8))
    change(s)
    with pytest.raises(ValueError):
        es.check(s)
    with pytest.raises(ValueError):
        es.check("not a stamp")


def test_an_acknowledgment_accepts_only_the_embedder_it_names():
    live = es.make("nomic-embed-text", "0.40.19", "none", _vec(12))
    assert es.accepts("nomic-embed-text@0.40.19/none", live)
    assert es.accepts("  nomic-embed-text@0.40.19/none ", live)
    assert not es.accepts("nomic-embed-text@0.40.18/none", live)
    assert not es.accepts("nomic-embed-text@0.40.19/nomic", live)
    assert not es.accepts("", live) and not es.accepts(None, live)


def test_the_kept_probe_is_a_unit_vector():
    s = es.make("m", "1", "none", [3.0, 4.0])
    assert s["probe"] == [0.6, 0.8]
    assert math.isclose(es.probe_cosine(s, s), 1.0)
