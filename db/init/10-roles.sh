#!/bin/bash
# One-time database setup, run as the superuser of the database image (docs/data-model.md):
# creates the roles ekp_owner and ekp_api, installs pgvector and restricts the public schema.
# If TEST_POSTGRES_DB is set, it also creates that database for the integration tests and
# marks it, so that tests can recognise it (backend/tests/database_guard.py).
#
# PostgreSQL runs this file only when it creates an empty data volume. On an existing
# volume, run it by hand; it is safe to run again and also updates the role passwords:
#   docker compose exec db bash /docker-entrypoint-initdb.d/10-roles.sh
set -euo pipefail

# Only the superuser can set a database comment, so the application roles cannot mark a
# database as a test database. Keep in step with backend/tests/database_guard.py.
TEST_DATABASE_MARKER="ekp:integration-test-database"

# Check the variables without printing their values.
: "${POSTGRES_USER:?}" "${POSTGRES_DB:?}"
: "${MIGRATION_DATABASE_USER:?must be set}" "${MIGRATION_DATABASE_PASSWORD:?must be set}"
: "${API_DATABASE_USER:?must be set}" "${API_DATABASE_PASSWORD:?must be set}"
TEST_POSTGRES_DB="${TEST_POSTGRES_DB:-}"

fail() {
    echo "$1" >&2
    exit 1
}

# The script removes superuser rights from the roles it manages, so a wrong name could
# lock out the administrator.
if [[ "$MIGRATION_DATABASE_USER" == "$POSTGRES_USER" || "$API_DATABASE_USER" == "$POSTGRES_USER" ]]; then
    fail "MIGRATION_DATABASE_USER and API_DATABASE_USER must differ from POSTGRES_USER"
fi
if [[ "$MIGRATION_DATABASE_USER" == "$API_DATABASE_USER" ]]; then
    fail "MIGRATION_DATABASE_USER and API_DATABASE_USER must differ"
fi
# The integration tests destroy data in the test database, so it must never be the
# application database or a system database.
if [[ -n "$TEST_POSTGRES_DB" ]]; then
    case "$TEST_POSTGRES_DB" in
        "$POSTGRES_DB") fail "TEST_POSTGRES_DB must differ from POSTGRES_DB" ;;
        postgres | template0 | template1) fail "TEST_POSTGRES_DB must not be a system database" ;;
        *_test) ;;
        *) fail "TEST_POSTGRES_DB must end with _test" ;;
    esac
fi

# Passwords reach psql through its environment (\getenv), never through arguments, and
# format(%L) quotes them, so any character is allowed.
psql --no-psqlrc --set ON_ERROR_STOP=1 --quiet \
    --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
-- Errors must not repeat the statement, which contains a password.
\set VERBOSITY terse
\set SHOW_CONTEXT never
SET log_statement = 'none';
SET log_min_error_statement = 'panic';

\getenv owner_user MIGRATION_DATABASE_USER
\getenv owner_password MIGRATION_DATABASE_PASSWORD
\getenv api_user API_DATABASE_USER
\getenv api_password API_DATABASE_PASSWORD

-- Never change an existing superuser, whatever its name.
SELECT format('DO $guard$ BEGIN RAISE EXCEPTION %L; END $guard$',
              'Refusing to change the superuser role ' || rolname)
FROM pg_roles
WHERE rolname IN (:'owner_user', :'api_user') AND rolsuper
\gexec

SELECT format('CREATE ROLE %I', name)
FROM (VALUES (:'owner_user'), (:'api_user')) AS roles (name)
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name)
\gexec

-- Set on every run, so that an existing role also gets the expected attributes.
SELECT format(
    'ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD %L',
    name, password)
FROM (VALUES (:'owner_user', :'owner_password'), (:'api_user', :'api_password'))
    AS roles (name, password)
\gexec

-- Limits that apply even if the application has a fault. Role settings apply in every database.
SELECT format('ALTER ROLE %I SET statement_timeout = %L', :'api_user', '10s') \gexec
SELECT format('ALTER ROLE %I SET lock_timeout = %L', :'api_user', '5s') \gexec
SELECT format('ALTER ROLE %I SET idle_in_transaction_session_timeout = %L', :'api_user', '15s') \gexec
SQL

# Steps for each database: the application database and, if set, the test database.
# Arguments: database name, and "test" to mark it as the test database.
setup_database() {
    psql --no-psqlrc --set ON_ERROR_STOP=1 --quiet \
        --username "$POSTGRES_USER" --dbname "$1" \
        --set marker="$TEST_DATABASE_MARKER" --set is_test="${2:-}" <<'SQL'
\set VERBOSITY terse
\getenv owner_user MIGRATION_DATABASE_USER
\getenv api_user API_DATABASE_USER

-- Only a superuser can install pgvector 0.8.7, so the migrations cannot do it.
CREATE EXTENSION IF NOT EXISTS vector;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'api_user') \gexec
SELECT format('GRANT USAGE, CREATE ON SCHEMA public TO %I', :'owner_user') \gexec

-- Mark the test database, and make sure no other database carries the mark.
SELECT CASE
    WHEN :'is_test' = 'test' THEN format('COMMENT ON DATABASE %I IS %L', current_database(), :'marker')
    ELSE format('COMMENT ON DATABASE %I IS NULL', current_database())
END
FROM pg_database
WHERE datname = current_database()
  AND (:'is_test' = 'test' OR shobj_description(oid, 'pg_database') = :'marker')
\gexec
SQL
}

setup_database "$POSTGRES_DB"

if [[ -n "$TEST_POSTGRES_DB" ]]; then
    psql --no-psqlrc --set ON_ERROR_STOP=1 --quiet \
        --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
        --set test_db="$TEST_POSTGRES_DB" <<'SQL'
SELECT format('CREATE DATABASE %I', :'test_db')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'test_db')
\gexec
SQL
    setup_database "$TEST_POSTGRES_DB" test
    echo "Database roles are ready: $MIGRATION_DATABASE_USER, $API_DATABASE_USER; test database: $TEST_POSTGRES_DB"
else
    echo "Database roles are ready: $MIGRATION_DATABASE_USER, $API_DATABASE_USER"
fi
