"""The host contract stays exact, and check() names what is missing.

These run with no backend installed: the modules are read as source, and the
check is driven against a stand-in `app` package put in sys.modules.
"""

import ast
import pathlib
import sys
import tomllib
import types

import pytest

import az_core
from az_core import host_contract

SRC = pathlib.Path(az_core.__file__).resolve().parent
PYPROJECT = SRC.parents[1] / "pyproject.toml"
OWN = {"__init__.py", "host_contract.py"}
# The modules that import nothing from a host, and the tests below hold them
# to that: the two that serve a repository's files and its CI, not a running
# backend (az_core 1.1.0, 2026-11-29), the clock every backend reads its
# stored timestamps from (1.3.0, 2026-11-30), and the authenticator code's
# step check with the clock it reads (1.4.0, 2026-11-30), and the parser for
# a numeric setting (1.5.0, 2026-11-30), and the repository-advisory scan
# (1.7.0, 2026-11-30), and the vector store (1.8.0, 2026-12-01), which a
# backend builds with its own settings and which reads nothing of the
# backend's, with the embedder stamp it keeps and the two halves of the tool
# that moves a store into it (vector_export runs in an image with no az_core
# at all), and the one splitter every document door cuts with (1.10.0,
# 2026-12-31).
TOOLS = {"advisory_floors.py", "scanned_images.py", "clock.py", "totp.py", "env_num.py",
         "repo_advisories.py", "vector_store.py", "embedder_stamp.py", "vector_export.py",
         "vector_import.py", "chunking.py"}


def _modules():
    return sorted(p for p in SRC.glob("*.py") if p.name not in OWN)


def _backend_modules():
    return [p for p in _modules() if p.name not in TOOLS]


def _host_uses(path):
    """{module: names} for every `app` import in one module's source:
    `from app.x import a` reads a from app.x; `from app import x` reads
    whatever attributes the module then takes from x."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    uses, aliases = {}, {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert not a.name.startswith("app."), (
                    f"{path.name}: `import {a.name}` - use `from {a.name} import ...` "
                    "so the contract can see the names")
        if isinstance(node, ast.ImportFrom) and node.module and (
                node.module == "app" or node.module.startswith("app.")):
            if node.module == "app":
                for a in node.names:
                    aliases[a.asname or a.name] = "app." + a.name
                    uses.setdefault("app." + a.name, set())
            else:
                uses.setdefault(node.module, set()).update(a.name for a in node.names)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id in aliases):
            uses[aliases[node.value.id]].add(node.attr)
    return uses


def _all_uses():
    total = {}
    for p in _modules():
        for module, names in _host_uses(p).items():
            total.setdefault(module, set()).update(names)
    return total


def test_the_package_holds_the_backend_modules():
    # The nine that came here byte for byte (1.0.0), and the eval hold (1.9.0).
    assert [p.stem for p in _backend_modules()] == sorted([
        "access_log", "body_limit", "boot_history", "closing_stream", "eval_hold",
        "model_catalog", "pii", "restore_flag", "self_check", "turn_guard"])


def test_the_tool_modules_are_there_and_take_nothing_from_a_host():
    assert {p.name for p in _modules()} - {p.name for p in _backend_modules()} == TOOLS
    for p in _modules():
        if p.name in TOOLS:
            assert _host_uses(p) == {}, p.name


def _listed(module):
    return (set(host_contract.HOST.get(module, ()))
            | set(host_contract.OPTIONAL.get(module, ())))


def test_every_host_name_a_module_uses_is_in_the_contract():
    uses = _all_uses()
    unlisted = sorted(f"{m}.{n}" for m, names in uses.items() for n in names
                      if n not in _listed(m))
    unlisted += sorted(m for m in uses if m not in host_contract.HOST)
    assert not unlisted, f"used by az_core but not in HOST or OPTIONAL: {unlisted}"


def test_the_contract_lists_nothing_no_module_uses():
    uses = _all_uses()
    stale = sorted(m for m in host_contract.HOST if m not in uses)
    stale += sorted(f"{m}.{n}" for table in (host_contract.HOST, host_contract.OPTIONAL)
                    for m, names in table.items()
                    for n in names if n not in uses.get(m, set()))
    assert not stale, f"in the contract but used by no module: {stale}"


def test_an_optional_name_is_never_also_required():
    both = sorted(f"{m}.{n}" for m, names in host_contract.OPTIONAL.items()
                  for n in names if n in host_contract.HOST.get(m, ()))
    assert not both, both


def test_every_optional_name_is_read_behind_hasattr():
    """An optional name read without its guard would raise on a backend that
    does not offer it, which is exactly what OPTIONAL promises cannot happen."""
    guarded = set()
    for p in _modules():
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "hasattr" and len(node.args) == 2
                    and isinstance(node.args[1], ast.Constant)):
                guarded.add(node.args[1].value)
    unguarded = sorted(f"{m}.{n}" for m, names in host_contract.OPTIONAL.items()
                       for n in names if n not in guarded)
    assert not unguarded, f"optional but read without a hasattr guard: {unguarded}"


def test_no_module_imports_another_through_the_host():
    """A packaged module that reached a sibling as `app.<sibling>` would break
    on every backend that deleted its copy: siblings import as az_core.*."""
    own = {p.stem for p in _modules()}
    crossed = sorted(m for m in _all_uses() if m.split(".", 1)[1] in own)
    assert not crossed, crossed


@pytest.fixture
def stand_in_host(monkeypatch):
    """A fake `app` package that meets the contract, entry by entry."""
    root = types.ModuleType("app")
    root.__path__ = []
    monkeypatch.setitem(sys.modules, "app", root)
    for module, names in host_contract.HOST.items():
        mod = types.ModuleType(module)
        for n in names:
            setattr(mod, n, object())
        monkeypatch.setitem(sys.modules, module, mod)
        setattr(root, module.split(".", 1)[1], mod)
    return root


def test_check_passes_when_the_host_offers_every_name(stand_in_host):
    assert host_contract.missing() == []
    host_contract.check()


def test_check_names_a_missing_name(stand_in_host, monkeypatch):
    monkeypatch.delattr(sys.modules["app.logger"], "log_error")
    assert host_contract.missing() == ["app.logger.log_error"]
    with pytest.raises(RuntimeError, match=r"app\.logger\.log_error"):
        host_contract.check()


def test_check_names_a_module_that_will_not_import(stand_in_host, monkeypatch):
    monkeypatch.delitem(sys.modules, "app.audit")
    gone = host_contract.missing()
    assert len(gone) == 1 and gone[0].startswith("app.audit ("), gone


def test_the_version_is_the_pyproject_version():
    with open(PYPROJECT, "rb") as f:
        assert az_core.__version__ == tomllib.load(f)["project"]["version"]
