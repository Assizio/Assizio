#!/usr/bin/env bash
# First start of the bundled PostgreSQL container only (the image runs scripts in
# /docker-entrypoint-initdb.d when the data volume is empty). Creates the app's login and
# database from the ASSET_REGISTER_DB_* variables that compose.yaml passes in.
#
# The image runs this file if it is executable and sources it otherwise, so it neither sets
# shell options nor calls exit: the entrypoint already stops on the first failed command.
# The temporary server it talks to listens on the Unix socket only.

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --no-password --no-psqlrc \
    --dbname postgres -f /opt/asset-register/create-app-database.sql
