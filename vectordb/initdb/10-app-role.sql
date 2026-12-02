-- The vector database's first start (2026-12-01): the role the backend signs
-- in as, and nothing more than it needs.
--
-- The Postgres image runs every file in /docker-entrypoint-initdb.d ONCE, on
-- the first start of an empty data volume, as the superuser over the local
-- socket (vectordb/Dockerfile copies this folder there). A volume that
-- already holds a database never runs it again: a change here reaches a new
-- volume only.
--
-- What it leaves:
--   - the pgvector extension, which only a superuser may create (its control
--     file does not mark it trusted);
--   - az_app, the backend's role: it signs in with VECTOR_DB_PASSWORD and
--     owns one schema of its own, az_app. A role's own schema comes first in
--     Postgres's default search path ("$user", public), so the backend's
--     unqualified table names land there and the vector type is found in
--     public. It is not a superuser, owns no database and can create nothing
--     outside that schema: a query that went wrong (or an injection, which
--     the store's bound parameters exist to prevent) reaches the vector
--     tables and nothing else - not COPY ... TO PROGRAM, not another
--     database, not a role.
--   - the superuser with NO password. The image needs one to start
--     (POSTGRES_PASSWORD, the same value), and this takes it away again, so
--     the superuser signs in only from inside this container, where the
--     image trusts its own socket and loopback (`docker compose exec
--     vectordb psql -U postgres`), never over the network, where every role
--     needs a password: the backend, which holds VECTOR_DB_PASSWORD, cannot
--     become it.
--
-- The password is read from the container's environment with psql's
-- \getenv and quoted by psql (:'...'), so it is never part of a command line
-- and never pasted into SQL by hand. When VECTOR_DB_PASSWORD is not set the
-- variable stays unset, the statement that uses it fails, ON_ERROR_STOP ends
-- the run and the container does not start: there is no role with an empty
-- password.

-- First, the superuser's password: everything below runs over the trusted
-- socket and needs none, and a first start cut short after this line leaves
-- no superuser that can sign in over the network. A start cut short before
-- the role exists never turns healthy (docker-compose.yml's healthcheck signs
-- in as az_app over TCP), so the backend never starts against it.
ALTER ROLE CURRENT_USER PASSWORD NULL;

\getenv app_password VECTOR_DB_PASSWORD

CREATE EXTENSION IF NOT EXISTS vector;

CREATE ROLE az_app LOGIN PASSWORD :'app_password'
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE SCHEMA az_app AUTHORIZATION az_app;

REVOKE ALL ON DATABASE :"DBNAME" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"DBNAME" TO az_app;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
