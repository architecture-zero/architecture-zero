"""The vector store as the stack deploys it (2026-12-01): Postgres with
pgvector, the compose file's vectordb service, in place of the chromadb the
backend embedded.

What these hold, read from the files a deployment runs:
  - the database is built from vectordb/Dockerfile on a pgvector base pinned
    by digest, runs as its postgres user (never root, gosu gone), with no
    capabilities, no new privileges and NO published port, on a network of
    its own that has no route out and that only the backend joins;
  - its health is read over TCP, so the backend - which waits for it to be
    healthy - never starts against the first start's socket-only server;
  - its password comes from VECTOR_DB_PASSWORD with no default anywhere, and
    the first-start script makes a backend role that is not a superuser and
    takes the superuser's network password away;
  - the frontend container is given its three display settings and nothing
    else from .env (it was given every secret there until this change);
  - chromadb is gone from the requirements and from every import, and the
    numerics the reranker runs on are pinned exactly;
  - .env.example names the two settings.
Each fails on the code before the change, where none of it existed.
"""
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "docker-compose.yml"
DOCKERFILE = REPO / "vectordb" / "Dockerfile"
INITDB = REPO / "vectordb" / "initdb" / "10-app-role.sql"

pytestmark = pytest.mark.skipif(not COMPOSE.exists(),
                                reason="docker-compose.yml is not in this checkout")


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def test_the_database_is_built_from_a_base_pinned_by_digest_and_runs_unprivileged():
    vdb = _compose()["services"]["vectordb"]
    assert vdb["build"]["context"] == "./vectordb"
    assert vdb["user"] == "postgres"
    assert vdb["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in vdb["security_opt"]
    text = DOCKERFILE.read_text(encoding="utf-8")
    (base,) = re.findall(r"^FROM\s+(\S+)", text, re.M)
    assert base.startswith("pgvector/pgvector:") and re.search(r"@sha256:[0-9a-f]{64}$", base), base
    assert re.findall(r"^USER\s+(\S+)", text, re.M)[-1] == "postgres"
    assert "rm -f /usr/local/bin/gosu" in text
    assert "apt-get upgrade" in text and "apt-mark hold" in text


def test_the_database_publishes_no_port_and_has_a_network_of_its_own():
    c = _compose()
    vdb, backend, frontend = (c["services"][n] for n in ("vectordb", "backend", "frontend"))
    assert "ports" not in vdb and "expose" not in vdb
    assert vdb["networks"] == ["vectors"]
    assert c["networks"]["vectors"]["internal"] is True
    assert sorted(backend["networks"]) == ["default", "vectors"]
    assert "networks" not in frontend          # the default network alone
    for name, svc in c["services"].items():
        if name not in ("backend", "vectordb"):
            assert "vectors" not in (svc.get("networks") or []), name


def test_the_backend_waits_for_a_database_its_role_signs_in_to():
    """Healthy only when the backend's role signs in over TCP with the
    password the backend holds and the superuser has none: a first start cut
    short, or a password changed on one side only, never turns healthy."""
    c = _compose()
    assert c["services"]["backend"]["depends_on"]["vectordb"]["condition"] == "service_healthy"
    kind, cmd = c["services"]["vectordb"]["healthcheck"]["test"]
    assert kind == "CMD-SHELL"
    # $$ in the file: compose leaves one $ for the container's shell to read.
    assert 'PGPASSWORD="$$VECTOR_DB_PASSWORD" psql' in cmd
    # By the container's network address: the image trusts its loopback, so a
    # sign-in at 127.0.0.1 would check no password.
    assert '-h "$$(hostname)" -U az_app -d az_vectors' in cmd and "127.0.0.1" not in cmd
    assert "rolsuper and rolpassword is not null" in cmd and "= 0" in cmd


def test_the_password_has_no_default_anywhere():
    raw = COMPOSE.read_text(encoding="utf-8")
    env = _compose()["services"]["vectordb"]["environment"]
    for key in ("POSTGRES_PASSWORD", "VECTOR_DB_PASSWORD"):
        assert env[key] == "${VECTOR_DB_PASSWORD:-}", key
    assert re.findall(r"\$\{VECTOR_DB_PASSWORD[^}]*\}", raw) == ["${VECTOR_DB_PASSWORD:-}"] * 2
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    assert re.search(r"^VECTOR_DB_PASSWORD=$", example, re.M)
    assert re.search(r"^# VECTOR_DATABASE_URL=postgresql://az_app@vectordb:5432/az_vectors$",
                     example, re.M)
    from app import database
    assert "@" in database.VECTOR_DATABASE_URL and ":" not in database.VECTOR_DATABASE_URL.split(
        "//", 1)[1].split("@", 1)[0], "the default URL carries no password"


def test_the_first_start_makes_a_role_that_is_not_a_superuser():
    sql = INITDB.read_text(encoding="utf-8")
    assert re.search(r"^\\getenv app_password VECTOR_DB_PASSWORD$", sql, re.M)
    role = re.search(r"CREATE ROLE az_app LOGIN PASSWORD :'app_password'([^;]*);", sql, re.S)
    assert role and all(w in role.group(1) for w in (
        "NOSUPERUSER", "NOCREATEDB", "NOCREATEROLE", "NOREPLICATION", "NOBYPASSRLS"))
    assert "CREATE SCHEMA az_app AUTHORIZATION az_app;" in sql
    assert "CREATE EXTENSION IF NOT EXISTS vector;" in sql
    assert "GRANT" not in sql.replace("GRANT CONNECT ON DATABASE", "")
    # The superuser's password goes FIRST, before anything a cut-short start
    # could leave half done.
    statements = [ln for ln in sql.splitlines() if ln and not ln.startswith("--")]
    assert statements[0] == "ALTER ROLE CURRENT_USER PASSWORD NULL;"


def test_the_frontend_is_given_its_display_settings_and_no_secret():
    fe = _compose()["services"]["frontend"]
    assert "env_file" not in fe
    assert sorted(fe["environment"]) == ["VITE_API_URL", "VITE_INSTANCE_NAME", "VITE_PRIMARY_COLOR"]


def test_chromadb_is_gone_and_the_numerics_are_pinned():
    req = (REPO / "backend" / "requirements.txt").read_text(encoding="utf-8")
    pins = dict(re.findall(r"^([A-Za-z0-9_.\[\]-]+)==(\S+)$", req, re.M))
    assert not any(k.lower().startswith("chromadb") for k in pins)
    assert "chromadb" not in "\n".join(l for l in req.splitlines() if not l.startswith("#"))
    assert pins["psycopg[binary]"] and pins["numpy"] and pins["onnxruntime"] and pins["tokenizers"]
    imports = re.compile(r"^\s*(import chromadb|from chromadb)", re.M)
    # The one exception, on purpose (az_core 1.8.0): the export half of the
    # store's migration runs in the OLD image, beside chromadb, and imports it
    # inside the function that opens the old store - never at the top, so the
    # new image imports the module and never chromadb.
    export = REPO / "packages" / "az-core" / "src" / "az_core" / "vector_export.py"
    for root in (REPO / "backend" / "app", REPO / "backend" / "scripts",
                 REPO / "backend" / "tests", REPO / "packages" / "az-core" / "src"):
        for path in root.rglob("*.py"):
            if path == export:
                continue
            assert not imports.search(path.read_text(encoding="utf-8")), path
    top = re.compile(r"^(import chromadb|from chromadb)", re.M)
    assert not top.search(export.read_text(encoding="utf-8"))
    assert len(imports.findall(export.read_text(encoding="utf-8"))) == 1
