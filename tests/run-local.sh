#!/usr/bin/env bash
# Run the SQL example tests against disposable PostgreSQL containers, one major
# version at a time, and remove each container afterwards.
#
# Usage: tests/run-local.sh [major-version ...]     (default: 18)
#   EXTENSIONS=1        also test pgvector, PostGIS, pgTAP and pg_cron examples, and
#                       report plpgsql_check findings for the PL/pgSQL functions
#   SQL_EXAMPLES_ARGS   extra arguments for tests/sql_examples.py, e.g. "--json out.json"
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
status=0
name=
trap '[ -z "$name" ] || docker rm -f "$name" >/dev/null 2>&1 || true' EXIT

for major in "${@:-18}"; do
  name="pgskill-examples-$major-$$"
  "$here/pg-container.sh" "$major" "$name"
  check=
  [ "${EXTENSIONS:-0}" != 1 ] || check=--plpgsql-check
  # shellcheck disable=SC2086
  python3 "$here/sql_examples.py" --container "$name" --strict $check ${SQL_EXAMPLES_ARGS:-} || status=1
  docker rm -f "$name" >/dev/null
  name=
done
exit "$status"
