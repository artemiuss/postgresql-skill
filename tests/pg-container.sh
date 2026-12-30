#!/usr/bin/env bash
# Start a disposable PostgreSQL container for the example tests and wait until
# it accepts connections. The data directory is a tmpfs, so nothing is written
# to Docker volumes; remove the container with `docker rm -f <name>`.
#
# Usage: tests/pg-container.sh <major-version> <container-name>
#   EXTENSIONS=1  install pgvector, PostGIS, pgTAP, pg_cron and plpgsql_check from the PGDG apt
#                 repository inside the container before PostgreSQL starts
set -euo pipefail

major=${1:?usage: pg-container.sh <major-version> <container-name>}
name=${2:?usage: pg-container.sh <major-version> <container-name>}

# The official images keep PGDATA under the declared volume:
# /var/lib/postgresql/data up to 17, /var/lib/postgresql/<major>/docker from 18.
if [ "$major" -ge 18 ]; then datadir=/var/lib/postgresql; else datadir=/var/lib/postgresql/data; fi

docker run -d --name "$name" \
  --tmpfs "$datadir:rw,size=1g" --shm-size=256m \
  -e POSTGRES_HOST_AUTH_METHOD=trust -e EXTENSIONS="${EXTENSIONS:-0}" \
  --entrypoint bash "postgres:$major" -c '
set -e
if [ "$EXTENSIONS" = 1 ]; then
  apt-get update -qq >/dev/null
  for pkg in pgvector postgis-3 postgis-3-scripts pgtap cron plpgsql-check; do
    if apt-get install -y -qq --no-install-recommends "postgresql-$PG_MAJOR-$pkg" >/dev/null 2>&1; then
      echo "installed: postgresql-$PG_MAJOR-$pkg"
    else
      echo "not available: postgresql-$PG_MAJOR-$pkg"
    fi
  done
fi
preload=pg_stat_statements
if [ -f "/usr/lib/postgresql/$PG_MAJOR/lib/pg_cron.so" ]; then preload="$preload,pg_cron"; fi
exec docker-entrypoint.sh postgres \
  -c shared_preload_libraries="$preload" -c cron.database_name=postgres \
  -c wal_level=logical -c max_replication_slots=10 -c max_wal_senders=10 \
  -c fsync=off -c synchronous_commit=off -c full_page_writes=off
' >/dev/null

for _ in $(seq 1 600); do
  if [ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" != true ]; then
    echo "container $name stopped:" >&2
    docker logs "$name" 2>&1 | tail -20 >&2
    exit 1
  fi
  if grep -q "PostgreSQL init process complete" < <(docker logs "$name" 2>&1) &&
     docker exec "$name" pg_isready -U postgres -q 2>/dev/null; then
    docker logs "$name" 2>&1 | grep -E '^(installed|not available):' || true
    echo "$name: PostgreSQL $major ready"
    exit 0
  fi
  sleep 1
done
echo "timed out waiting for $name" >&2
docker logs "$name" 2>&1 | tail -20 >&2
exit 1
