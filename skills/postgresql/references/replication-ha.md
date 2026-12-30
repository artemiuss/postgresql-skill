# Replication and High Availability

How to keep copies of a PostgreSQL database, fail over to them, and use them
for reads, upgrades and migrations. Related: [backup-recovery.md](backup-recovery.md)
(base backups, WAL archiving, PITR), [wal-operations.md](wal-operations.md)
(WAL internals), [connection-pooling.md](connection-pooling.md),
[monitoring-observability.md](monitoring-observability.md).

## Which Kind of Replication

| Need | Use | Notes |
|---|---|---|
| Standby for failover, read replicas | Physical streaming replication | Whole cluster, byte-identical, same major version and platform; standbys are read-only |
| No committed transaction lost on failover | Physical + synchronous commit | Commit waits for standby confirmation; adds a network round trip per commit |
| Copy some tables, or replicate across major versions | Logical replication | Per table; target is writable; DDL and (before 19) sequences are not replicated |
| Major version upgrade with minutes of downtime | Logical replication to a new cluster | See [Upgrading with Logical Replication](#upgrading-with-logical-replication) |
| Change data capture to Kafka, search, caches | Logical decoding (pgoutput, wal2json) | A consumer reads a logical slot |
| Recover from a bad `DELETE` | Not replication: PITR | Replicas apply the mistake within milliseconds |

Replication is not a backup. Keep base backups and archived WAL regardless.

## Physical Streaming Replication

### Primary

Defaults on current versions already allow replication: `wal_level =
replica`, `max_wal_senders = 10`, `max_replication_slots = 10`. What remains
is a role, a `pg_hba.conf` entry and, usually, a slot.

```sql
-- A role with only the REPLICATION attribute; give it a password from a
-- secret store, then rely on scram-sha-256 in pg_hba.conf:
--   host  replication  streamer  10.20.0.0/16  scram-sha-256
CREATE ROLE streamer WITH LOGIN REPLICATION;

-- One physical slot per standby: the primary keeps WAL until that standby has it
SELECT pg_create_physical_replication_slot('standby_b');
```

A slot whose standby is gone keeps WAL forever and fills the disk. Cap it:

```ini
max_slot_wal_keep_size = 100GB   # 13+; default -1 (unlimited). A slot past the cap is invalidated
idle_replication_slot_timeout = 2d   # 18+; invalidates slots unused this long (default 0 = off)
```

Without a slot, `wal_keep_size` (13+, default 0) keeps a fixed amount of WAL
for standbys that fall behind; if they fall further, they need WAL from the
archive or a fresh base backup.

### Standby

```bash
# On the new standby host, as the postgres OS user, into an empty data directory.
# -R writes primary_conninfo and primary_slot_name to postgresql.auto.conf and
# creates standby.signal; the password comes from ~/.pgpass
pg_basebackup -h db-a.internal -U streamer -D "$PGDATA" \
    --wal-method=stream --slot=standby_b -R --progress
```

Set `application_name=standby_b` in `primary_conninfo`: it is the name used in
`pg_stat_replication` and in `synchronous_standby_names`.

Settings on the standby that matter:

- `hot_standby` (default `on`): allows read-only queries.
- `max_standby_streaming_delay` / `max_standby_archive_delay` (default 30s
  each): how long WAL replay waits for conflicting queries before canceling
  them. Higher values mean fewer canceled reports and more replication lag.
- `hot_standby_feedback` (default `off`): when on, the primary does not
  vacuum away rows that standby queries still need. Fewer cancellations, but
  long standby queries now cause bloat on the primary, and the standby's
  slot holds back the primary's xmin horizon.

### Checking It

```sql
-- On the primary: one row per connected standby. The *_lag columns are
-- intervals measured from commit to standby confirmation (10+)
SELECT application_name, client_addr, state, sync_state,
       write_lag, flush_lag, replay_lag,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)) AS replay_behind
FROM pg_stat_replication;

-- Slots: inactive slots and their retained WAL. wal_status (13+) is
-- reserved / extended / unreserved / lost
SELECT slot_name, slot_type, active, wal_status,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained
FROM pg_replication_slots;

-- On a standby (all NULL on a primary)
SELECT pg_is_in_recovery()             AS standby,
       pg_last_wal_receive_lsn()       AS received,
       pg_last_wal_replay_lsn()        AS replayed,
       now() - pg_last_xact_replay_timestamp() AS since_last_replayed_commit;
```

`since_last_replayed_commit` grows on an idle primary even when the standby
is fully caught up; compare `received` with `replayed` before alerting on it.
On the standby, `pg_stat_wal_receiver` shows the connection to the primary.

## Synchronous Replication

```ini
# On the primary
synchronous_standby_names = 'ANY 1 (standby_b, standby_c)'   # quorum: any one of them
# 'FIRST 1 (standby_b, standby_c)'  priority: standby_b, standby_c if b is down
# 'standby_b'                       same as FIRST 1 (standby_b)
```

`synchronous_commit` decides how far a commit waits. It can be set per
transaction, so only critical writes pay for it:

| Value | Commit returns after |
|---|---|
| `off` | Nothing is flushed yet; a crash can lose the last commits, never corrupts |
| `local` | Local WAL flush only |
| `remote_write` | Synchronous standbys have written (not flushed) the WAL |
| `on` (default) | Synchronous standbys have flushed the WAL |
| `remote_apply` | Synchronous standbys have applied it: their queries see it |

```sql
BEGIN;
SET LOCAL synchronous_commit = remote_apply;
-- ... a write that must be visible on the standbys when COMMIT returns ...
COMMIT;
```

If fewer synchronous standbys are reachable than the setting demands, commits
wait indefinitely. Run at least one more standby than the quorum needs, or let
the HA manager relax the setting when a standby dies.

## Reading From Standbys

- Route read-only work (reports, search pages) to standbys; keep anything that
  reads its own recent writes on the primary, or wait for the standby.
- libpq and most drivers accept several hosts:
  `host=db-a,db-b,db-c target_session_attrs=read-write` finds the primary;
  `primary`, `standby`, `prefer-standby` and `read-only` are accepted since
  14. `load_balance_hosts=random` (libpq 16+) spreads connections.
- Long queries on standbys either get canceled by replay or delay it (see the
  standby settings above). Give reporting its own standby with long delays.

### Read Your Own Writes

Record the primary's WAL position after the write commits, and read from a
standby only once it has replayed that far.

```sql
-- On the primary, after COMMIT; store it in the user's session.
-- The insert position is never behind the commit record
SELECT pg_current_wal_insert_lsn();

-- On the standby before reading (NULL on a primary): if false, retry briefly
-- or go to the primary
SELECT pg_last_wal_replay_lsn() >= '0/3000148'::pg_lsn AS caught_up;
```

PostgreSQL 19 adds `WAIT FOR LSN`, which blocks on the standby until replay
reaches the position. It is a top-level command, not usable inside functions,
procedures or `DO` blocks.

```sql
WAIT FOR LSN '0/3000148' WITH (MODE 'standby_replay', TIMEOUT '2s');
```

## Failover

### Promoting a Standby

```sql
-- On the standby; waits up to 60 seconds for promotion by default
SELECT pg_promote();
```

From the shell, `pg_ctl promote -D "$PGDATA"` does the same.
`promote_trigger_file` was removed in 16.

Before promoting by hand: make sure the old primary is really down and
cannot come back (fence it: stop the service, cut its network, or revoke its
storage), and prefer the standby with the highest received LSN. Two primaries
accepting writes (split brain) is far worse than a few minutes of downtime.

### Bringing the Old Primary Back

A failed primary usually has WAL the new primary never received, so it cannot
simply follow. `pg_rewind` rewinds its data directory to the point where the
timelines diverged, after which it starts as a standby (create
`standby.signal`, set `primary_conninfo`). It needs `wal_log_hints = on` or
data checksums enabled on the old primary, and the old server must have shut
down cleanly or be stopped. Otherwise, rebuild it with `pg_basebackup`.

### Automating It

PostgreSQL has no built-in failover manager. Use one that relies on a
consensus store or quorum so that only one node can be primary: Patroni
(etcd, Consul or ZooKeeper), pg_auto_failover (monitor node), or the
operator of your Kubernetes or cloud platform. What to verify in any of them:

- Fencing or leader leases, so a partitioned old primary stops accepting writes.
- A maximum lag beyond which a standby is not promoted (data loss budget).
- `pg_rewind` (or reclone) for the old primary.
- How clients find the new primary: a health-checked proxy (HAProxy against
  Patroni's REST API), DNS, a virtual IP, or multi-host connection strings.
- Regular failover drills; an untested failover path is not HA.

### Logical Slots Across Failover

Logical replication slots used to exist only on the primary, so subscribers
and CDC consumers broke after failover. Since 17, a logical slot created with
`failover = true` (or a subscription created `WITH (failover = true)`) is
copied to standbys that set `sync_replication_slots = on` (with
`hot_standby_feedback = on`, `primary_slot_name`, and a `dbname` in
`primary_conninfo`).
`synchronized_standby_slots` on the primary makes logical consumers wait
until those standbys have the WAL, so a promoted standby is never behind its
logical consumers.

## Logical Replication

A **publication** on the source names the changes to send; a
**subscription** on the target connects, copies the existing rows, then
applies the stream. Requirements and limits:

- `wal_level = logical` on the publisher (restart). In 19, a server with
  `wal_level = replica` switches to logical WAL on its own while logical
  slots exist (`effective_wal_level` shows the level in use).
- Tables must exist on the subscriber; columns are matched by name.
- `UPDATE` and `DELETE` need a replica identity: the primary key by default,
  otherwise `REPLICA IDENTITY USING INDEX` (a unique, non-partial index on
  `NOT NULL` columns) or `FULL` (slow on the subscriber without an index).
- Not replicated: DDL, large objects, and sequence values (19+ publishers
  can publish sequences `FOR ALL SEQUENCES`; subscribers then sync them with
  `ALTER SUBSCRIPTION ... REFRESH SEQUENCES`).
- The subscriber's connection role needs `SELECT` on the published tables
  for the initial copy (plus `REPLICATION` or superuser rights for the slot).
- Conflicts (for example a duplicate key on the subscriber) stop the apply
  worker until resolved; `ALTER SUBSCRIPTION ... SKIP` (15+) skips the failing
  transaction, `disable_on_error` (15+) disables instead of retrying.

```sql
-- On the publisher
CREATE TABLE data.parcels (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    depot_code  text NOT NULL,
    weight_kg   numeric(8,3) NOT NULL,
    recipient   text,
    status      text NOT NULL DEFAULT 'received'
);

CREATE PUBLICATION parcels_pub FOR TABLE data.parcels;

-- 15+: row filters and column lists. UPDATE/DELETE need the filter and the
-- list to cover the replica identity columns
CREATE PUBLICATION parcels_north_pub
    FOR TABLE data.parcels (id, depot_code, weight_kg, status)
    WHERE (depot_code LIKE 'N%');

-- 15+: every table in a schema, including tables created there later
CREATE PUBLICATION data_schema_pub FOR TABLES IN SCHEMA data;

-- Inserts and updates only
CREATE PUBLICATION parcels_no_delete_pub FOR TABLE data.parcels
    WITH (publish = 'insert, update');

SELECT pubname, schemaname, tablename FROM pg_publication_tables;
```

```sql
-- PostgreSQL 19+: everything except some tables, and sequences
CREATE PUBLICATION most_tables_pub FOR ALL TABLES EXCEPT (TABLE data.parcels);
CREATE PUBLICATION sequences_pub FOR ALL SEQUENCES;
```

```sql
-- On the subscriber. Keep the password out of the catalog: use a ~/.pgpass
-- file of the server's OS user, or a password-less method such as certificates
CREATE SUBSCRIPTION parcels_sub
    CONNECTION 'host=db-a.internal dbname=logistics user=parcel_reader'
    PUBLICATION parcels_pub
    WITH (copy_data = true, disable_on_error = true);

-- After adding tables to the publication
ALTER SUBSCRIPTION parcels_sub REFRESH PUBLICATION;

-- Per-table state: i = init, d = copying, s = synced, r = ready
SELECT srrelid::regclass, srsubstate FROM pg_subscription_rel;
SELECT subname, received_lsn, latest_end_lsn, last_msg_receipt_time FROM pg_stat_subscription;
```

`DROP SUBSCRIPTION` also drops the slot on the publisher. If the publisher is
unreachable, first `ALTER SUBSCRIPTION ... DISABLE` and
`SET (slot_name = NONE)`, then drop the slot on the publisher by hand later.

To turn an existing physical standby into a logical subscriber without
copying the data again, use `pg_createsubscriber` (17+).

## Upgrading with Logical Replication

Downtime is the time to stop writes, sync sequences and switch connections.

1. Build the new cluster on the new major version. Copy roles
   (`pg_dumpall --roles-only`) and the schema (`pg_dump --schema-only`).
2. On the old cluster: `wal_level = logical`, give every table a primary key
   or replica identity, `CREATE PUBLICATION upgrade_pub FOR ALL TABLES`.
3. On the new cluster: create the subscription; wait until every table in
   `pg_subscription_rel` is `r` and the lag is near zero. Build large indexes
   after the copy if the copy is slow.
4. Freeze DDL on the old cluster for the duration.
5. Cut over: stop application writes; wait for the subscriber to catch up;
   copy sequence values with `setval`; point
   applications at the new cluster.
6. Drop the subscription on the new cluster, then the publication on the old.
   Keep the old cluster until the new one has run cleanly for a while.

```sql
-- Step 5 helper, run on the OLD cluster: setval statements for the new one
SELECT format('SELECT setval(%L, %s, true);',
              schemaname || '.' || sequencename, last_value)
FROM pg_sequences
WHERE last_value IS NOT NULL;
```

Sequence sync through replication (`FOR ALL SEQUENCES` plus
`ALTER SUBSCRIPTION ... REFRESH SEQUENCES`) needs a 19+ publisher, that is,
an old cluster already on 19; upgrades from 18 or older use the `setval`
step.

Alternatives: `pg_upgrade --link` (minutes of downtime, no second copy of
the data). Since 17, `pg_upgrade` also migrates logical slots and
subscriptions when the old cluster is 17 or newer, so existing logical
replication survives the upgrade.

## Monitoring Checklist

| Check | Source | Alert when |
|---|---|---|
| Standby connected | `pg_stat_replication` row per expected `application_name` | Missing |
| Replay lag | `replay_lag`, or bytes from `replay_lsn` | Over your data-loss or staleness budget |
| Slot retention | `pg_replication_slots`: `active`, `wal_status`, retained bytes | Inactive slot, `wal_status` not `reserved`, retained bytes growing |
| Subscription apply | `pg_stat_subscription`, `pg_stat_subscription_stats` (15+, error counts) | Errors, no messages for minutes |
| Synchronous standbys | `sync_state` in `pg_stat_replication` | Fewer `sync`/`quorum` rows than required |
| Standby query cancellations | `pg_stat_database_conflicts` on the standby | Rising counts |
