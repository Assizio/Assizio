-- Creates the asset register's own login and database (psql script).
--
-- Run by deploy/postgres/initdb/10-create-app-database.sh when the bundled PostgreSQL
-- container starts with an empty data volume. Organisations bringing their own server can
-- run it the same way (docs/DEPLOY.md). The values come from environment variables, so the
-- password never appears on a command line or in psql's history:
--   ASSET_REGISTER_DB_USER       login name (default asset_register)
--   ASSET_REGISTER_DB_NAME       database name (default asset_register)
--   ASSET_REGISTER_DB_PASSWORD   the login's password: letters and digits, at least 24
--
-- The login owns its database and nothing else: it is not a superuser and cannot create
-- databases or roles. Other logins lose the default right to connect to the database.

\set ON_ERROR_STOP on
\set QUIET on

\set app_user asset_register
\set app_db asset_register
\getenv app_user ASSET_REGISTER_DB_USER
\getenv app_db ASSET_REGISTER_DB_NAME
\getenv app_password ASSET_REGISTER_DB_PASSWORD

\if :{?app_password}
\else
DO $$ BEGIN RAISE EXCEPTION 'ASSET_REGISTER_DB_PASSWORD is not set'; END $$;
\endif

-- Names are plain identifiers; the password must be safe to put inside DATABASE_URL.
SELECT :'app_user' ~ '^[a-z_][a-z0-9_]{0,62}$' AS user_ok,
       :'app_db' ~ '^[a-z_][a-z0-9_]{0,62}$' AS db_ok,
       :'app_password' ~ '^[A-Za-z0-9]{24,}$' AS password_ok \gset

\if :user_ok
\else
DO $$ BEGIN RAISE EXCEPTION 'ASSET_REGISTER_DB_USER must be lower-case letters, digits and underscores'; END $$;
\endif
\if :db_ok
\else
DO $$ BEGIN RAISE EXCEPTION 'ASSET_REGISTER_DB_NAME must be lower-case letters, digits and underscores'; END $$;
\endif
\if :password_ok
\else
DO $$ BEGIN RAISE EXCEPTION 'ASSET_REGISTER_DB_PASSWORD must be at least 24 letters and digits'; END $$;
\endif

CREATE ROLE :"app_user" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    PASSWORD :'app_password';
CREATE DATABASE :"app_db" OWNER :"app_user";
REVOKE ALL ON DATABASE :"app_db" FROM PUBLIC;

\echo Created login :app_user and database :app_db (owned by :app_user, not a superuser).
