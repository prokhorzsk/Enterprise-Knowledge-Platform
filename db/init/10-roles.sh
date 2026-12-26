#!/bin/bash
# One-time database setup, run as the superuser of the database image (docs/data-model.md):
# creates the roles ekp_owner and ekp_api, installs pgvector and restricts the public schema.
#
# PostgreSQL runs this file only when it creates an empty data volume. On an existing
# volume, run it by hand; it is safe to run again and also updates the role passwords:
#   docker compose exec db bash /docker-entrypoint-initdb.d/10-roles.sh
set -euo pipefail

# Check the variables without printing their values.
: "${POSTGRES_USER:?}" "${POSTGRES_DB:?}"
: "${MIGRATION_DATABASE_USER:?must be set}" "${MIGRATION_DATABASE_PASSWORD:?must be set}"
: "${API_DATABASE_USER:?must be set}" "${API_DATABASE_PASSWORD:?must be set}"

# The script removes superuser rights from the roles it manages, so a wrong name could
# lock out the administrator.
if [[ "$MIGRATION_DATABASE_USER" == "$POSTGRES_USER" || "$API_DATABASE_USER" == "$POSTGRES_USER" ]]; then
    echo "MIGRATION_DATABASE_USER and API_DATABASE_USER must differ from POSTGRES_USER" >&2
    exit 1
fi
if [[ "$MIGRATION_DATABASE_USER" == "$API_DATABASE_USER" ]]; then
    echo "MIGRATION_DATABASE_USER and API_DATABASE_USER must differ" >&2
    exit 1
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

-- Only a superuser can install pgvector 0.8.7, so the migrations cannot do it.
CREATE EXTENSION IF NOT EXISTS vector;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'api_user') \gexec
SELECT format('GRANT USAGE, CREATE ON SCHEMA public TO %I', :'owner_user') \gexec

-- Limits that apply even if the application has a fault.
SELECT format('ALTER ROLE %I SET statement_timeout = %L', :'api_user', '10s') \gexec
SELECT format('ALTER ROLE %I SET lock_timeout = %L', :'api_user', '5s') \gexec
SELECT format('ALTER ROLE %I SET idle_in_transaction_session_timeout = %L', :'api_user', '15s') \gexec
SQL

echo "Database roles are ready: $MIGRATION_DATABASE_USER, $API_DATABASE_USER"
