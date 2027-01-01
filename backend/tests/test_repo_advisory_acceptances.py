"""Every accepted repository advisory keeps its reason true (2026-11-30, az_core
1.7.0, the fleet desk's Stage 4).

The daily dependency scan reads each pinned package's own repository advisories
(`python -m az_core.repo_advisories`) and fails on a pin in a published range,
unless backend/repo-advisories-accepted.txt accepts the advisory with a reason.
A reason is a claim about this code; these guards read the code for it, so an
acceptance cannot outlive the fact it stands on. One text on all five surfaces:
a guard for an advisory a surface does not accept still holds there, and costs
nothing.

FIX:
  - every accepted advisory has a guard here, and every guard's claim holds
  - pydantic's three: no multi-host DSN type, no Fraction field, no pydantic
    dataclass or pydantic-validated TypedDict under app/
  - anyio's: no call to run_process or open_process under app/
  - APScheduler's: every scheduler is built on the default in-memory job store
    (the advisory is the persistent stores' pickle.loads)
  - ecdsa's (the Minerva timing attack, every version, no fix; pip-audit's
    PYSEC-2026-1325): no ES* algorithm named and no ecdsa import under app/
  - SQLAlchemy's compiler placeholder injection (GHSA-r8f3-r58r-x62g, below
    2.0.59; accepted 2026-12-07, no longer accepted since the bump to 2.0.59 on
    2026-12-18, and the guard kept): it needs input in a SQL name
    or an inline value, so none of the options that render or rewrite them
    (schema_translate_map, literal_binds, postgresql_regconfig) named anywhere;
    in a module that imports sqlalchemy, no label, column, table or quoted name
    from anything but a string constant; no text() SQL formatted from a
    function's own parameter (one assignment deep)
  - Pillow's ImageMath crash (GHSA-rr9w-vmjp-9cg9, through 13.0.0; accepted
    2026-12-31 until 13.1.0 is out): no ImageMath under app/, nor in fastembed
    or qrcode, the two installed packages that bring Pillow in
CONTROL:
  - the scan reads each guarded fact the way a planted source shows it
"""
import ast
import importlib.metadata
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP = ROOT / "app"
ACCEPTED = ROOT / "repo-advisories-accepted.txt"


def _sources():
    return [(p, p.read_text(encoding="utf-8-sig")) for p in sorted(APP.rglob("*.py"))
            if "__pycache__" not in p.parts]


def _names(tree):
    """Every name and attribute a module reads, and every name it imports."""
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            out.update((a.asname or a.name).split(".")[-1] for a in n.names)
            if isinstance(n, ast.ImportFrom) and n.module:
                out.add(n.module)
    return out


MULTI_HOST = {"MultiHostUrl", "PostgresDsn", "MongoDsn", "RedisDsn", "AmqpDsn", "KafkaDsn",
              "NatsDsn", "MySQLDsn", "MariaDBDsn", "CockroachDsn", "ClickHouseDsn", "SnowflakeDsn"}


def _uses(source, names):
    return sorted(names & _names(ast.parse(source)))


def _multi_host(src):
    return _uses(src, MULTI_HOST)


def _fraction(src):
    return _uses(src, {"Fraction"})


def _pydantic_dataclass_or_typeddict(src):
    tree = ast.parse(src)
    hits = []
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module in ("pydantic.dataclasses",):
            hits.append("pydantic.dataclasses")
        if isinstance(n, ast.ImportFrom) and n.module == "pydantic" and any(a.name == "dataclasses" for a in n.names):
            hits.append("pydantic dataclasses")
    names = _names(tree)
    if "TypedDict" in names and ({"TypeAdapter", "BaseModel"} & names):
        hits.append("a TypedDict in a module that validates with pydantic")
    return hits


def _anyio_process(src):
    return _uses(src, {"run_process", "open_process"})


ES_ALGORITHMS = {"ES256", "ES256K", "ES384", "ES512"}


def _ecdsa_path(src):
    """An ES* algorithm named anywhere (a JWT signed or checked with ECDSA), or
    the ecdsa package imported: the paths the Minerva timing attack needs."""
    tree = ast.parse(src)
    hits = sorted({n.value for n in ast.walk(tree)
                   if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in ES_ALGORITHMS})
    for n in ast.walk(tree):
        if isinstance(n, ast.Import) and any(a.name.split(".")[0] == "ecdsa" for a in n.names):
            hits.append("import ecdsa")
        if isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] == "ecdsa":
            hits.append("from ecdsa")
    return hits


def _persistent_jobstore(src):
    tree = ast.parse(src)
    hits = [n for n in ("SQLAlchemyJobStore", "RedisJobStore", "MongoDBJobStore", "add_jobstore")
            if n in _names(tree)]
    for n in ast.walk(tree):
        if (isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")).endswith("Scheduler")
                and any(k.arg == "jobstores" for k in n.keywords)):
            hits.append("a scheduler built with jobstores=")
    return hits


def _imagemath(src):
    """Pillow's ImageMath imported or read, from any module path."""
    return sorted(n for n in _names(ast.parse(src)) if n.split(".")[-1] == "ImageMath")


SQL_INLINE_OPTIONS = {"schema_translate_map", "literal_binds", "postgresql_regconfig"}
SQL_NAMERS = {"literal_column", "column", "table", "quoted_name", "label", "Table"}


def _imports_sqlalchemy(tree):
    return any((isinstance(n, ast.Import) and any(a.name.split(".")[0] == "sqlalchemy" for a in n.names))
               or (isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] == "sqlalchemy")
               for n in ast.walk(tree))


def _formatted_names(node):
    """The names a SQL string is formatted with: an f-string's values, the right
    side of a % format, a .format() call's arguments."""
    parts = []
    if isinstance(node, ast.JoinedStr):
        parts = [v.value for v in node.values if isinstance(v, ast.FormattedValue)]
    elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mod, ast.Add)):
        parts = [node.left, node.right]
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        parts = list(node.args) + [k.value for k in node.keywords]
    return {n.id for p in parts for n in ast.walk(p) if isinstance(n, ast.Name)}


def _sql_from_input(src):
    """The paths GHSA-r8f3-r58r-x62g needs: input in a SQL identifier (a label,
    a column, table or schema name) or a value rendered inline."""
    tree = ast.parse(src)
    hits = []
    for n in ast.walk(tree):
        if isinstance(n, ast.keyword) and n.arg in SQL_INLINE_OPTIONS:
            hits.append(n.arg)
        elif isinstance(n, ast.Constant) and n.value in SQL_INLINE_OPTIONS:
            hits.append(n.value)
        elif isinstance(n, ast.Attribute) and n.attr in SQL_INLINE_OPTIONS:
            hits.append(n.attr)
    if _imports_sqlalchemy(tree):
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call) or not n.args:
                continue
            name = n.func.id if isinstance(n.func, ast.Name) else getattr(n.func, "attr", "")
            first = n.args[0]
            if name in SQL_NAMERS and not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                hits.append("%s(%s)" % (name, ast.unparse(first)[:40]))
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        a = fn.args
        tainted = {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs}
        tainted |= {x.arg for x in (a.vararg, a.kwarg) if x}
        for _ in range(2):  # a parameter passed on through one or two assignments
            for s in ast.walk(fn):
                if isinstance(s, ast.Assign) and {x.id for x in ast.walk(s.value) if isinstance(x, ast.Name)} & tainted:
                    tainted |= {t.id for t in s.targets if isinstance(t, ast.Name)}
        for n in ast.walk(fn):
            if (isinstance(n, ast.Call) and n.args
                    and (n.func.id if isinstance(n.func, ast.Name) else getattr(n.func, "attr", "")) == "text"):
                used = _formatted_names(n.args[0]) & tainted
                if used:
                    hits.append("text() formatted from %s in %s()" % (", ".join(sorted(used)), fn.name))
    return hits


GUARDS = {
    "GHSA-r8f3-r58r-x62g": ("no SQL name or inline value from input", _sql_from_input),
    "GHSA-955g-x97g-8mcp": ("no multi-host DSN type", _multi_host),
    "GHSA-gj4f-r7mf-jjxh": ("no Fraction field", _fraction),
    "GHSA-3r8g-cqwr-jr29": ("no pydantic dataclass or pydantic-validated TypedDict", _pydantic_dataclass_or_typeddict),
    "GHSA-g36m-r6gw-cj73": ("no anyio run_process or open_process", _anyio_process),
    "GHSA-2r6w-vc63-g3hx": ("schedulers on the in-memory job store only", _persistent_jobstore),
    "GHSA-wj6h-64fc-37mp": ("no ECDSA: no ES* algorithm and no ecdsa import", _ecdsa_path),
    "GHSA-rr9w-vmjp-9cg9": ("no use of Pillow's ImageMath", _imagemath),
}


def _accepted():
    out = {}
    for line in ACCEPTED.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            ghsa, _, reason = line.partition("=")
            out[ghsa] = reason
    return out


def test_every_accepted_advisory_has_a_reason_and_a_guard():
    accepted = _accepted()
    assert accepted, "the acceptance file holds none: delete it, or this test is vacuous"
    for ghsa, reason in accepted.items():
        assert re.fullmatch(r"GHSA-[0-9a-z]{4}-[0-9a-z]{4}-[0-9a-z]{4}", ghsa), ghsa
        assert reason.strip(), "%s is accepted without a reason" % ghsa
        assert ghsa in GUARDS, "%s is accepted with no guard in this file to keep its reason true" % ghsa


def test_every_guarded_fact_holds_in_this_backend():
    sources = _sources()
    # A moved or empty app/ would pass every guard on nothing read.
    assert len(sources) >= 20 and any(p.name == "main.py" for p, _ in sources), len(sources)
    for ghsa, (claim, check) in GUARDS.items():
        found = {p.relative_to(ROOT).as_posix(): hits for p, src in sources if (hits := check(src))}
        assert found == {}, "%s's reason (%s) no longer holds: %s" % (ghsa, claim, found)


def test_the_packages_that_bring_pillow_in_do_not_use_imagemath():
    """The ImageMath acceptance speaks for installed code too: qrcode draws the
    MFA setup code with Pillow, and fastembed imports it. Each is read as
    installed, so a bump that starts to use ImageMath fails here."""
    for package in ("fastembed", "qrcode"):
        files = [f for f in importlib.metadata.files(package) or [] if f.suffix == ".py"]
        assert len(files) >= 10, "%s: read %d files" % (package, len(files))
        found = [str(f) for f in files if _imagemath(f.read_text(encoding="utf-8"))]
        assert found == [], "%s uses ImageMath, the acceptance no longer holds: %s" % (package, found)


def test_control_each_guard_sees_its_fact_in_a_planted_source():
    assert _multi_host("from pydantic import PostgresDsn\nX: PostgresDsn\n") == ["PostgresDsn"]
    assert _fraction("from fractions import Fraction\nclass M:\n    x: Fraction\n") == ["Fraction"]
    assert _pydantic_dataclass_or_typeddict("from pydantic.dataclasses import dataclass\n")
    assert _pydantic_dataclass_or_typeddict(
        "from typing import TypedDict\nfrom pydantic import TypeAdapter\nclass T(TypedDict):\n    a: int\n")
    assert _anyio_process("import anyio\nasync def f(p):\n    await anyio.run_process(p)\n") == ["run_process"]
    assert _persistent_jobstore("from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore\n")
    assert _persistent_jobstore("s = BackgroundScheduler(jobstores={'default': x})\n")
    assert _persistent_jobstore("s = BackgroundScheduler(timezone='UTC')\n") == []
    assert _ecdsa_path("from jose import jwt\njwt.encode(c, k, algorithm='ES256')\n") == ["ES256"]
    assert _ecdsa_path("from ecdsa import SigningKey\n") == ["from ecdsa"]
    assert _ecdsa_path("ALGORITHM = 'HS256'\nPAT = r'id_(?:rsa|ecdsa)'\n") == []
    assert _imagemath("from PIL import ImageMath\n") == ["ImageMath"]
    assert _imagemath("import PIL.ImageMath\n") == ["ImageMath"]
    assert _imagemath("from PIL.ImageMath import lambda_eval\n") == ["PIL.ImageMath"]
    assert _imagemath("import PIL\nPIL.ImageMath.lambda_eval(f, a=a)\n") == ["ImageMath"]
    assert _imagemath("from PIL import Image\n# PIL.ImageMath would be faster\n") == []
    # SQLAlchemy's (GHSA-r8f3-r58r-x62g): each path seen, and the shapes this backend uses left alone
    assert _sql_from_input("e = engine.execution_options(schema_translate_map={'t': 'main'})\n") == ["schema_translate_map"]
    assert _sql_from_input("s = q.compile(compile_kwargs={'literal_binds': True})\n") == ["literal_binds"]
    assert _sql_from_input("from sqlalchemy import select\ndef f(c, q):\n    return select(c.label(q))\n") == ["label(q)"]
    assert _sql_from_input("from sqlalchemy import literal_column\nx = literal_column(name)\n") == ["literal_column(name)"]
    assert _sql_from_input("from sqlalchemy import text\ndef f(db, col):\n    db.execute(text(f'SELECT {col} FROM t'))\n") == [
        "text() formatted from col in f()"]
    assert _sql_from_input("from sqlalchemy import text\ndef f(db, col):\n    c = col.strip()\n    db.execute(text('SELECT %s' % c))\n") == [
        "text() formatted from c in f()"]
    assert _sql_from_input("from sqlalchemy import select\nx = select(t.c.a.label('total'))\n") == []
    assert _sql_from_input("from sqlalchemy import text\nSTALE = 'SELECT 1'\ndef f(db, days):\n"
                           "    db.execute(text(f'DELETE FROM m WHERE s IN ({STALE})'), {'d': days})\n") == []
    assert _sql_from_input("import embedder_stamp\nx = embedder_stamp.label(live)\n") == []
