# Backup and Recovery

What to back up, with which tool, how to restore to a point in time, and how
to prove that the backups work. Two numbers drive every choice: the **RPO**
(how much committed data may be lost) and the **RTO** (how long the restore
may take).

The examples protect a clinic scheduling database `clinic` (tables
`data.patients`, `data.appointments`); paths and bucket names are
placeholders.

Related: [replication-ha.md](replication-ha.md) (standbys are not backups),
[wal-operations.md](wal-operations.md) (WAL, checkpoints),
[monitoring-observability.md](monitoring-observability.md).

## Choosing a Method

| Method | Captures | RPO | Restore time | Use for |
|---|---|---|---|---|
| `pg_dump` / `pg_dumpall --globals-only` | One database's objects and data, as of the dump's snapshot | Time since the last dump | Grows with data size (rebuilds every index) | Portable copies, single-table restores, upgrades across major versions, small databases |
| `pg_basebackup` + WAL archive | The whole cluster, file by file, plus all changes since | Seconds to minutes (the WAL not yet archived) | Copy time plus WAL replay | Production PITR without extra tooling |
| pgBackRest, WAL-G, Barman | Same as above, with parallelism, compression, encryption, retention, verification | Same | Same, faster | **Production default** |
| Provider snapshots and PITR (RDS, Cloud SQL, Azure) | Managed for you | Provider-defined, typically minutes | Minutes to hours | Managed services, where physical access is not available |

Rules that hold for all of them:

- **A backup you have not restored is a hope.** Restore regularly, automatically,
  and measure the time against the RTO.
- **Keep copies apart**: at least one copy off the database host, one in another
  location or account, ideally one that cannot be deleted from the production
  credentials (object lock, separate account).
- **Replicas are not backups.** A `DROP TABLE` or a bad `UPDATE` replicates
  within milliseconds.
- **Back up the globals and configuration too**: roles and tablespaces
  (`pg_dumpall --globals-only`), `postgresql.conf`, `pg_hba.conf`, and the
  encryption keys or passwords the backups depend on, stored separately.

## Logical Backups: pg_dump

| Format | Flag | Parallel dump / restore | Selective restore | Notes |
|---|---|---|---|---|
| Custom | `-Fc` | No / yes (`pg_restore -j`) | Yes | Default choice; compressed |
| Directory | `-Fd` | Yes / yes | Yes | Fastest for large databases |
| Plain SQL | `-Fp` | No / no | No (edit the file) | Readable, restored with `psql` |
| Tar | `-Ft` | No / no | Yes | Rarely needed |

```bash
#!/usr/bin/env bash
set -euo pipefail                               # any failure, also inside a pipe, stops the script
db=clinic
dir=/srv/backups/logical
stamp=$(date -u +%Y%m%dT%H%M%SZ)

pg_dump --format=directory --jobs=4 --compress=zstd:5 \
        --file="$dir/$db-$stamp.partial" "$db"  # zstd needs pg_dump 16+; use -Z 6 (gzip) before
pg_restore --list "$dir/$db-$stamp.partial" > /dev/null   # the table of contents is readable
mv "$dir/$db-$stamp.partial" "$dir/$db-$stamp"

pg_dumpall --globals-only > "$dir/globals-$stamp.sql"     # roles, tablespaces (no passwords on managed services)
aws s3 cp --recursive "$dir/$db-$stamp" "s3://clinic-backups/logical/$db-$stamp/"
find "$dir" -maxdepth 1 -name "$db-*" -mtime +14 -exec rm -rf {} +
```

- The dump is a consistent snapshot (it runs in one repeatable-read
  transaction) but holds `ACCESS SHARE` locks on every table it dumps for the
  whole run: `ALTER TABLE` and other DDL wait for it.
- `pg_dump` of a newer major version can dump older servers; restore into the
  same or a newer major version.
- Planner statistics are not in a dump by default; run `ANALYZE` after the
  restore (18+: `pg_dump --statistics` includes them).
- Useful options: `--exclude-table-data='data.audit_*'`, `--schema=data`,
  `--filter=FILE` (17+), `--no-owner --no-privileges` for copies into another
  environment.

Restore:

```bash
createdb --template=template0 clinic_restore
pg_restore --dbname=clinic_restore --jobs=4 --exit-on-error /srv/backups/logical/clinic-20250603T020000Z
psql -d clinic_restore -c 'ANALYZE'
```

`--single-transaction` (all or nothing) cannot be combined with `--jobs`.
A plain SQL dump is restored with `psql -v ON_ERROR_STOP=1 -1 -f dump.sql`.

## Physical Backups: pg_basebackup

`pg_basebackup` copies the data directory over a replication connection
(role with `REPLICATION`, a `replication` line in `pg_hba.conf`):

```bash
pg_basebackup --pgdata=/srv/backups/base/20250603 --label=base-20250603 \
              --format=tar --compress=client-zstd:5 \
              --wal-method=stream --checkpoint=fast --progress
pg_verifybackup --format=tar --no-parse-wal /srv/backups/base/20250603
# tar format: 18+, and only without WAL parsing; plain-format backups verify fully
```

- `--wal-method=stream` (the default) also copies the WAL written during the
  backup, so the backup restores on its own. With `--wal-method=none` it is
  useless without the WAL archive.
- Every backup has a `backup_manifest` with file checksums, which
  `pg_verifybackup` checks.
- **Incremental backups (17+)**: set `summarize_wal = on`, then
  `pg_basebackup --incremental=PREVIOUS/backup_manifest`. Before restoring,
  merge the chain with `pg_combinebackup FULL INCR1 INCR2 -o RESTORED`.
- For your own scripts around file-system snapshots use the low-level API
  `pg_backup_start()` / `pg_backup_stop()` (renamed from
  `pg_start_backup`/`pg_stop_backup` in 15); its output must be written into
  the backup as `backup_label`.

## Continuous WAL Archiving

A base backup plus every WAL segment since then allows recovery to any moment
after the backup. Settings (archiving needs `wal_level` `replica` or
`logical`, which is the default):

| Setting | Value | Note |
|---|---|---|
| `archive_mode` | `on` | Requires a restart |
| `archive_command` or `archive_library` (15+) | Your tool's command or module | Exactly one of them |
| `archive_timeout` | `60` to `300` (seconds) | Forces a segment switch on quiet servers, so the RPO is bounded; every switch archives a full 16 MB segment |
| `wal_compression` | `on`, or `lz4`/`zstd` (15+) | Smaller full-page images, less to archive |

The archive command must return 0 only when the segment is durably stored,
must never overwrite a different file of the same name, and must return
non-zero on any error so that PostgreSQL retries (and keeps the segment).
With a backup tool this is one line:

```text
archive_command = 'pgbackrest --stanza=clinic archive-push %p'
archive_command = 'wal-g wal-push %p'
```

A minimal script for a mounted archive directory, if no tool can be used:

```bash
#!/usr/bin/env bash
# archive_command = '/usr/local/bin/archive-wal %p %f'
set -euo pipefail
src=$1 name=$2 dest=/mnt/wal_archive
if [ -e "$dest/$name" ]; then
    cmp -s "$src" "$dest/$name" && exit 0      # same segment archived before (retry after a crash)
    echo "archive-wal: $name exists with different content" >&2
    exit 1                                      # never overwrite
fi
cp "$src" "$dest/.$name.tmp"
sync "$dest/.$name.tmp"
mv "$dest/.$name.tmp" "$dest/$name"
sync "$dest"
```

While the command fails, segments pile up in `pg_wal` and can fill the disk.
Watch the archiver:

```sql
SELECT archived_count,
       last_archived_wal,
       now() - last_archived_time AS since_last_success,
       failed_count,
       last_failed_wal,
       last_failed_time
FROM pg_stat_archiver;

-- Segments waiting to be archived (superuser or pg_monitor)
SELECT count(*) AS waiting
FROM pg_ls_archive_statusdir()
WHERE name LIKE '%.ready';
```

Alert when `last_failed_time` is newer than `last_archived_time`, or when
`since_last_success` exceeds a few times `archive_timeout`.

### Retention: deleting old WAL safely

WAL in the archive is needed from the start of the **oldest base backup you
keep**. Deleting by file age or by the current checkpoint breaks restores of
older backups.

- With pgBackRest, WAL-G or Barman, use their retention settings; they delete
  backups and the WAL that belongs to them together.
- With plain files, delete the expired backups first, then remove the WAL
  older than the oldest backup you keep. Every base backup writes a history
  file `<segment>.<offset>.backup` into the archive that contains its label;
  find the one of the oldest kept backup and pass its name:

```bash
set -euo pipefail
oldest=$(ls -d /srv/backups/base/*/ | sort | head -n 1)          # oldest backup still kept
hist=$(grep -l "^LABEL: base-$(basename "$oldest")\$" /mnt/wal_archive/*.backup)
pg_archivecleanup -n /mnt/wal_archive "$(basename "$hist")"      # dry run: lists what would go
pg_archivecleanup    /mnt/wal_archive "$(basename "$hist")"
```

  Do not take simply the oldest `.backup` file in the archive: before 17,
  `pg_archivecleanup` never deletes history files, so those of long-deleted
  backups stay behind (17+: `-b` removes the older ones too).

`archive_cleanup_command = 'pg_archivecleanup /path %r'` on a standby is only
for an archive that this one standby reads alone; it removes WAL that base
backups may still need.

## Point-in-Time Recovery

Before a risky change, create a named point to return to (superuser by
default; needs `wal_level` `replica` or higher):

```sql
SELECT pg_create_restore_point('before-appointments-migration');
```

Restore steps for a server installed from packages (adapt paths and service
names; with a backup tool, its `restore` command replaces steps 3 to 5):

```bash
# 1. Stop the server and keep the damaged data directory for analysis
sudo systemctl stop postgresql@18-main
sudo mv /var/lib/postgresql/18/main /var/lib/postgresql/18/main.damaged

# 2. Recreate the directory with the right owner and mode
sudo install -d -o postgres -g postgres -m 700 /var/lib/postgresql/18/main

# 3. Unpack the base backup and the WAL streamed with it
sudo -u postgres tar -xf /srv/backups/base/20250603/base.tar.zst --zstd -C /var/lib/postgresql/18/main
sudo -u postgres tar -xf /srv/backups/base/20250603/pg_wal.tar -C /var/lib/postgresql/18/main/pg_wal   # streamed WAL stays uncompressed

# 4. Recovery settings: where WAL comes from and where to stop
sudo -u postgres tee -a /var/lib/postgresql/18/main/postgresql.auto.conf > /dev/null <<'EOF'
restore_command = 'cp /mnt/wal_archive/%f %p'
recovery_target_time = '2025-06-03 14:29:00+00'
recovery_target_action = 'promote'
EOF

# 5. Request recovery and start
sudo -u postgres touch /var/lib/postgresql/18/main/recovery.signal
sudo systemctl start postgresql@18-main
```

(`tee -a` appends because the restored `postgresql.auto.conf` keeps the old
server's `ALTER SYSTEM` settings.) Tablespaces come as extra tar files named by
their OID and must be unpacked to their original or remapped locations. The
server replays WAL up to the target, then promotes and starts a new timeline;
check the log for `recovery stopping before commit ...` and `archive recovery
complete`.

| Target | Stops at |
|---|---|
| `recovery_target_time` | A timestamp (with time zone!) |
| `recovery_target_name` | A point from `pg_create_restore_point()` |
| `recovery_target_lsn` | A WAL position |
| `recovery_target_xid` | A transaction ID |
| `recovery_target = 'immediate'` | The earliest consistent point of the backup |
| none | The end of the available WAL |

- `recovery_target_inclusive` (default `on`) stops after the target; set it
  `off` to stop just before the transaction that did the damage.
- `recovery_target_action`: `pause` (default: inspect with read-only queries,
  then `SELECT pg_wal_replay_resume()` to promote), `promote` or `shutdown`.
- A test or forensic restore must not archive into the production archive:
  start it with `archive_mode = off`.

## Recovering a Few Tables or Rows

Restoring the whole cluster to undo one bad `DELETE` loses every other change
since. Instead restore a copy elsewhere (PITR to a separate server, or
`pg_restore` of the last dump into a scratch database), then copy the needed
rows back through a staging table.

1. In production, create the staging table:

```sql
CREATE SCHEMA IF NOT EXISTS recovery;
CREATE TABLE recovery.appointments_restored (LIKE data.appointments);
```

2. Restore the table from the dump into a scratch database and copy the rows
   over:

```bash
set -euo pipefail
createdb clinic_rows
psql -d clinic_rows -v ON_ERROR_STOP=1 -c 'CREATE SCHEMA data'
pg_restore --dbname=clinic_rows --table=appointments --exit-on-error \
           /srv/backups/logical/clinic-20250603T020000Z
psql -d clinic_rows -v ON_ERROR_STOP=1 \
     -c "\copy (SELECT * FROM data.appointments WHERE starts_at >= '2025-06-03') TO STDOUT" |
psql -d clinic -v ON_ERROR_STOP=1 -c '\copy recovery.appointments_restored FROM STDIN'
dropdb clinic_rows
```

3. Merge in one transaction, so that a failure leaves production unchanged:

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';

INSERT INTO data.appointments
OVERRIDING SYSTEM VALUE                       -- keep the original identity values
SELECT r.*
FROM recovery.appointments_restored AS r
WHERE NOT EXISTS (SELECT 1 FROM data.appointments AS a WHERE a.id = r.id);

-- Explicit ids do not advance the identity sequence
SELECT setval(pg_get_serial_sequence('data.appointments', 'id'),
              (SELECT max(id) FROM data.appointments));
COMMIT;

DROP TABLE recovery.appointments_restored;
```

Replacing a whole table works the same way: `TRUNCATE` and `INSERT ... SELECT`
inside one transaction (other sessions keep seeing the old contents until
commit). Foreign keys from other tables stop the `TRUNCATE`; `CASCADE` would
empty those tables too.

## Verifying Backups

- **Every backup**: `pg_verifybackup` for physical backups, `pg_restore --list`
  for dumps; check sizes against the previous run.
- **Regularly (weekly or better)**: restore the latest backup on a scratch
  server, recover to the latest available WAL, start it, and run checks:

```sql
-- On the restored copy: did recovery reach recent data?
SELECT pg_is_in_recovery()          AS still_recovering,
       max(created_at)              AS newest_appointment
FROM data.appointments;

-- Exact row counts of the important tables, to compare with production
SELECT 'patients' AS table_name, count(*) FROM data.patients
UNION ALL
SELECT 'appointments', count(*) FROM data.appointments;
```

- With data checksums enabled (default for new clusters from 18;
  `initdb --data-checksums` before), `pg_basebackup` verifies page checksums
  while copying and reports corruption. `pg_amcheck` checks B-tree indexes and
  heap tables on the restored copy.
- Record the restore duration: it is the real RTO.

## Scheduling and Monitoring

Run backups from the OS or the orchestrator (cron, systemd timers, the backup
tool's scheduler, a Kubernetes operator), not from inside the database.
Alert on:

- the age of the newest successful backup (from the tool's `info` or `status`
  command, or the timestamp of the newest file);
- archiver failures and the number of `.ready` segments (query above);
- free space on the archive and on the `pg_wal` volume;
- the result and duration of the last restore test.

## Containers and Managed Services

- **Docker**: run tools inside the container so client and server versions
  match: `docker exec clinic-db pg_dump -U postgres -Fc clinic > clinic.dump`.
  The data volume of the official `postgres` image is mounted at
  `/var/lib/postgresql/data` up to 17 and at `/var/lib/postgresql` from 18
  (the data directory moved to `/var/lib/postgresql/18/docker`); an 18 image
  started with the old mount point refuses to start. A volume snapshot of a
  running container is a valid backup only if the file system snapshot is
  atomic across the data directory and `pg_wal`.
- **Kubernetes**: operators such as CloudNativePG (Barman Cloud) and Crunchy
  PGO (pgBackRest) configure base backups, WAL archiving to object storage and
  PITR declaratively; prefer them to hand-written CronJobs.
- **Managed services** (RDS, Aurora, Cloud SQL, Azure) provide automated
  backups with PITR and manual snapshots, but no file-level or replication
  access for `pg_basebackup`. Set the retention period, copy snapshots to a
  second region or account, and keep periodic `pg_dump` exports for
  portability. A PITR restore creates a new instance: plan for the endpoint
  change.
