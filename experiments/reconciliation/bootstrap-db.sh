#!/bin/sh
# Fresh dedicated database only. No passwords created here.
# Operator enables login for wat_app through the approved secret channel.
set -eu
psql --quiet --set=ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE ROLE wat_app NOLOGIN;
CREATE SCHEMA wat_evidence AUTHORIZATION wat_owner;
REVOKE ALL ON SCHEMA wat_evidence FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CONNECT, TEMPORARY ON DATABASE wat_evidence FROM PUBLIC;
GRANT CONNECT ON DATABASE wat_evidence TO wat_app;
SET search_path TO wat_evidence, pg_catalog;
\i /wat-init/postgres_schema.sql
GRANT USAGE ON SCHEMA wat_evidence TO wat_app;
GRANT SELECT, INSERT, UPDATE ON wat_conversation TO wat_app;
GRANT SELECT, INSERT ON wat_message, wat_conflict, wat_checkpoint TO wat_app;
GRANT UPDATE (current_version,current_observation,stamp) ON wat_message TO wat_app;
GRANT UPDATE (resolution) ON wat_conflict TO wat_app;
GRANT UPDATE (revision,digest) ON wat_checkpoint TO wat_app;
GRANT SELECT, INSERT ON wat_message_version, wat_import, wat_import_key, wat_import_link,
    wat_extraction_link, wat_enrichment_request, wat_ack TO wat_app;
GRANT SELECT, INSERT ON wat_command, wat_event, wat_extraction TO wat_app;
SQL
