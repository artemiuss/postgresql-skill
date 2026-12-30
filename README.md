# PostgreSQL Skill

An [Agent Skill](https://agentskills.io/) for designing, writing, reviewing and
operating PostgreSQL databases: schema and PL/pgSQL conventions, lock-safe
migrations, query tuning, and the internals needed to debug production
behavior.

Examples target PostgreSQL 15 through 19. Features that need a newer release
are marked with the version that introduced them.

## Installation

With the [`skills`](https://github.com/vercel-labs/skills) CLI:

```bash
npx skills add artemiuss/postgresql-skill
```

The skill lives in [`skills/postgresql/`](skills/postgresql/), so only
`SKILL.md`, `references/` and `THIRD_PARTY_NOTICES.md` are installed; the
tests and CI configuration stay in this repository. Add `-g` for a user-level
install, `-a <agent>` to pick the agent.

To install by hand, copy `skills/postgresql/` into your agent's skills
directory (for Claude Code: `~/.claude/skills/postgresql/` or
`.claude/skills/postgresql/` in a project).

## What It Covers

[`SKILL.md`](skills/postgresql/SKILL.md) holds the working rules, the defaults
for new code (schemas, naming, data types, a review checklist), version notes
and an index; the agent opens only the reference files a task needs.

- Schema design: data types, naming, keys, indexes and constraints, schema
  layout with an `api` layer of `SECURITY DEFINER` routines
- PL/pgSQL: coding standards adapted from the Trivadis guidelines, table API
  patterns, error handling, testing with pgTAP
- Changes and delivery: migrations, lock-safe schema changes, CI/CD
- Performance: `EXPLAIN`, `pg_stat_statements`, monitoring, partitioning,
  bulk operations
- Data patterns: JSONB, full-text search, pgvector, PostGIS, time series,
  queues, event sourcing, window functions, analytics, data warehousing
- Security: row-level security, audit logging, encryption, sessions
- Operations: connection pooling, process model, memory, MVCC, vacuum and
  bloat, WAL, storage, replication, backup and recovery
- Oracle to PostgreSQL migration

## Testing

Every ```` ```sql ```` example in the skill runs against real PostgreSQL
servers in disposable Docker containers.

```bash
tests/run-local.sh 15 18                # one container per major version
EXTENSIONS=1 tests/run-local.sh 19      # also pgvector, PostGIS, pgTAP, pg_cron,
                                        # and a plpgsql_check report
python3 tests/check_links.py            # relative links and #anchors
python3 tests/sql_examples.py --list migrations.md   # blocks and their hashes
```

`tests/sql_examples.py` gives each Markdown file a fresh database and runs its
blocks in document order. Blocks that cannot run as written (templates,
fragments, version- or extension-specific examples, intentional errors) are
listed with a reason in `tests/expectations/<file>.txt`; setup a file assumes
lives in `tests/fixtures/<file>.sql`. GitHub Actions runs the examples on
PostgreSQL 15, 16, 17, 18 and 19 with the extensions, and checks links, on
every push and pull request.

## Credits

See [THIRD_PARTY_NOTICES.md](skills/postgresql/THIRD_PARTY_NOTICES.md): five
operations references come from PlanetScale's database-skills (MIT), and the
PL/pgSQL coding standards adapt the Trivadis PL/SQL & SQL Coding Guidelines
(Apache-2.0).
