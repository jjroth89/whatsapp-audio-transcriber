#!/bin/sh
# Shared Micelio Data Hub PostgreSQL initialization.
# Cluster superuser (`POSTGRES_USER=data_hub_admin`) is operator-only.
# Each logical project gets a dedicated non-superuser owner role and a
# least-privilege NOLOGIN runtime role (`conversation_owner` / `conversation_app`).
set -eu
psql --quiet --set=ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
REVOKE CONNECT, TEMPORARY ON DATABASE postgres FROM PUBLIC;
REVOKE CONNECT, TEMPORARY ON DATABASE template1 FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE ROLE conversation_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
CREATE ROLE conversation_app NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;

CREATE DATABASE conversation_sync OWNER conversation_owner;
REVOKE CONNECT, TEMPORARY ON DATABASE conversation_sync FROM PUBLIC;
GRANT CONNECT ON DATABASE conversation_sync TO conversation_app;

\c conversation_sync
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA conversation_sync AUTHORIZATION conversation_owner;
REVOKE ALL ON SCHEMA conversation_sync FROM PUBLIC;

SET ROLE conversation_owner;
SET search_path TO conversation_sync, pg_catalog;
\i /data-hub-init/postgres_schema.sql
GRANT USAGE ON SCHEMA conversation_sync TO conversation_app;
GRANT SELECT, INSERT, UPDATE ON conversation TO conversation_app;
GRANT SELECT, INSERT ON conversation_message, conversation_conflict, conversation_checkpoint TO conversation_app;
GRANT UPDATE (current_version,current_observation,stamp) ON conversation_message TO conversation_app;
GRANT UPDATE (resolution) ON conversation_conflict TO conversation_app;
GRANT UPDATE (revision,digest) ON conversation_checkpoint TO conversation_app;
GRANT SELECT, INSERT ON conversation_message_version, conversation_import, conversation_import_key, conversation_import_link,
    conversation_extraction_link, conversation_enrichment_request, conversation_ack TO conversation_app;
GRANT SELECT, INSERT ON conversation_command, conversation_event, conversation_extraction TO conversation_app;
GRANT SELECT, INSERT ON conversation_principal TO conversation_app;
GRANT UPDATE (label, consumer, metadata, revoked_at) ON conversation_principal TO conversation_app;
GRANT SELECT, INSERT ON conversation_metadata TO conversation_app;
GRANT SELECT, INSERT, DELETE ON conversation_grant TO conversation_app;
GRANT UPDATE (permissions, consumer, granted_at, granted_by_principal_id) ON conversation_grant TO conversation_app;
RESET ROLE;
SQL
