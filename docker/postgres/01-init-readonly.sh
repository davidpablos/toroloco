#!/bin/sh
set -eu

RO_USER="${POSTGRES_RO_USER:-toroloco_ro}"
RO_PASSWORD="${POSTGRES_RO_PASSWORD:-toroloco_ro_change_me}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
    DO \$\$
    BEGIN
        IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '${RO_USER}') THEN
            CREATE ROLE ${RO_USER} LOGIN PASSWORD '${RO_PASSWORD}';
        END IF;
    END
    \$\$;

    GRANT CONNECT ON DATABASE "${POSTGRES_DB}" TO ${RO_USER};
    GRANT USAGE ON SCHEMA public TO ${RO_USER};
    GRANT SELECT ON ALL TABLES IN SCHEMA public TO ${RO_USER};
    ALTER DEFAULT PRIVILEGES FOR ROLE "${POSTGRES_USER}" IN SCHEMA public
        GRANT SELECT ON TABLES TO ${RO_USER};
    -- Built-in read-only role allowing postgres_exporter to inspect pg_stat_* views safely
    GRANT pg_monitor TO ${RO_USER};
EOSQL
