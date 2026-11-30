#!/bin/sh
# Fresh dedicated Conversation Sync logical database initialization.
# Operator enables login for conversation_app through the approved protected channel.
set -eu
psql --quiet --set=ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE ROLE conversation_app NOLOGIN;
CREATE SCHEMA conversation_sync AUTHORIZATION conversation_owner;
REVOKE ALL ON SCHEMA conversation_sync FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CONNECT, TEMPORARY ON DATABASE conversation_sync FROM PUBLIC;
GRANT CONNECT ON DATABASE conversation_sync TO conversation_app;
SET search_path TO conversation_sync, pg_catalog;
\i /data-hub-init/postgres_schema.sql
GRANT USAGE ON SCHEMA conversation_sync TO conversation_app;
GRANT SELECT, INSERT, UPDATE ON conversation TO conversation_app;
GRANT SELECT, INSERT ON conversation_message, conversation_conflict, conversation_checkpoint TO conversation_app;
GRANT UPDATE (current_version, current_observation, stamp) ON conversation_message TO conversation_app;
GRANT UPDATE (resolution) ON conversation_conflict TO conversation_app;
GRANT UPDATE (revision, digest) ON conversation_checkpoint TO conversation_app;
GRANT SELECT, INSERT ON conversation_message_version, conversation_import, conversation_import_key, conversation_import_link,
    conversation_extraction_link, conversation_enrichment_request, conversation_ack TO conversation_app;
GRANT SELECT, INSERT ON conversation_command, conversation_event, conversation_extraction TO conversation_app;
SQL
