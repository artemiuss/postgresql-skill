# Job Queues in PostgreSQL

A table plus `FOR UPDATE SKIP LOCKED` makes a dependable work queue when the
database is already there: jobs are enqueued in the same transaction as the
business change that causes them, workers compete without blocking each other,
and retries, delays and dead jobs are ordinary columns. This file builds one
for background document rendering and webhook delivery, then covers waking
workers with `LISTEN`/`NOTIFY`, scheduling, housekeeping, and the point where
a dedicated broker is the better tool.

## When a Table Queue Fits

| Use a table queue when | Prefer a message broker or log when |
|---|---|
| Jobs must exist if and only if the business transaction commits | Producers and consumers are separate services without a shared database |
| Job volume is moderate and each job is worth a row (measure your own peak) | Volume makes the table's update and vacuum churn the bottleneck, or payloads are large |
| Each job is done by one worker | Many independent consumers must each see every message (fan-out) |
| You want to query, fix and replay jobs with SQL | Consumers replay a retained stream from an offset |

Delivery semantics, stated plainly:

- A job is claimed by one worker at a time; `SKIP LOCKED` only decides who
  gets which row.
- Processing is **at least once**. A worker can finish the work and crash
  before it records completion; the job then runs again. Make handlers
  idempotent (idempotency key on the receiving side, upserts, "already done"
  checks).
- Effects are exactly once only when the job's work is itself a change in the
  same database, committed in the same transaction that marks the job done.
- Order is approximate. Workers take the oldest available jobs, but concurrent
  workers, retries and skipped locked rows mean jobs can finish out of order.
  Jobs that must run in sequence need a per-key serialization (see
  [Ordering per key](#ordering-per-key)).

## The Jobs Table

```sql
CREATE TABLE data.jobs (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    queue        text NOT NULL,                     -- 'render_pdf', 'webhook'
    payload      jsonb NOT NULL,
    dedupe_key   text,                              -- optional: one active job per key
    priority     smallint NOT NULL DEFAULT 100,     -- lower runs first
    run_at       timestamptz NOT NULL DEFAULT now(),
    state        text NOT NULL DEFAULT 'queued'
                 CHECK (state IN ('queued', 'running', 'done', 'dead')),
    attempts     integer NOT NULL DEFAULT 0,
    max_attempts integer NOT NULL DEFAULT 8,
    leased_by    text,
    lease_until  timestamptz,
    last_error   text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz
);

-- What workers scan: only claimable rows, in claim order
CREATE INDEX jobs_claim_idx ON data.jobs (queue, priority, run_at, id)
    WHERE state = 'queued';

-- Expired leases are found without scanning finished jobs
CREATE INDEX jobs_lease_idx ON data.jobs (lease_until) WHERE state = 'running';

-- At most one queued or running job per dedupe key
CREATE UNIQUE INDEX jobs_dedupe_uk ON data.jobs (queue, dedupe_key)
    WHERE dedupe_key IS NOT NULL AND state IN ('queued', 'running');

-- A queue table is updated constantly: vacuum it early and often
ALTER TABLE data.jobs SET (autovacuum_vacuum_scale_factor = 0.01,
                          autovacuum_analyze_scale_factor = 0.02);

CREATE ROLE queue_worker NOLOGIN;
```

Keep payloads small (ids and parameters, not documents): every state change
writes a new row version, and the payload is copied with it unless it was
large enough to be stored out of line (TOAST).

## Enqueueing

Enqueue in the transaction that creates the reason for the job. If that
transaction rolls back, the job never existed; this is the transactional
outbox pattern without a separate outbox table.

```sql
CREATE FUNCTION api.enqueue_job(
    in_queue      text,
    in_payload    jsonb,
    in_run_at     timestamptz DEFAULT now(),
    in_priority   integer DEFAULT 100,
    in_dedupe_key text DEFAULT NULL
)
RETURNS bigint                      -- NULL when an active job with this dedupe key exists
LANGUAGE sql
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
    INSERT INTO data.jobs (queue, payload, run_at, priority, dedupe_key)
    VALUES (in_queue, in_payload, in_run_at, in_priority, in_dedupe_key)
    ON CONFLICT (queue, dedupe_key) WHERE dedupe_key IS NOT NULL AND state IN ('queued', 'running')
    DO NOTHING
    RETURNING id;
$$;

REVOKE EXECUTE ON FUNCTION api.enqueue_job(text, jsonb, timestamptz, integer, text) FROM PUBLIC;
-- GRANT EXECUTE on it to the application roles that create jobs

-- Invoice 7 is finalized: render it, and tell the customer's endpoint in 5 minutes
BEGIN;
SELECT api.enqueue_job('render_pdf', '{"invoice_id": 7}', in_dedupe_key => 'invoice:7');
SELECT api.enqueue_job('webhook', '{"event": "invoice.finalized", "invoice_id": 7}',
                       in_run_at => now() + interval '5 minutes');
COMMIT;

-- A second request for the same invoice while the first is pending is ignored
SELECT api.enqueue_job('render_pdf', '{"invoice_id": 7}', in_dedupe_key => 'invoice:7') AS duplicate;
```

For many jobs at once, insert them with one `INSERT ... SELECT` (or `COPY`)
rather than one call per job.

## Claiming Jobs

There are two ways to own a job while working on it.

| | Lease (claim, commit, work, report) | Held lock (work inside the claiming transaction) |
|---|---|---|
| How | `UPDATE ... SET state = 'running', lease_until = ...` and commit | `SELECT ... FOR UPDATE SKIP LOCKED`, do the work, mark done, commit |
| Worker crash | Job waits until the lease expires, then is retried | Lock disappears with the session; job is immediately claimable |
| Long jobs (seconds or more) | Fine | Holds a transaction open: blocks vacuum cleanup everywhere, ties up a connection |
| External side effects (HTTP, email) | Use this | Avoid |
| Work that is only SQL in this database | Works | Exactly-once: the work and "done" commit together |

### Lease-based claim

```sql
CREATE FUNCTION api.claim_jobs(
    in_queue     text,
    in_worker    text,
    in_limit     integer DEFAULT 10,
    in_lease_for interval DEFAULT interval '5 minutes'
)
RETURNS TABLE (job_id bigint, job_payload jsonb, job_attempt integer)
LANGUAGE sql
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
    WITH picked AS MATERIALIZED (
        SELECT j.id
        FROM data.jobs j
        WHERE j.queue = in_queue
          AND j.state = 'queued'
          AND j.run_at <= now()
        ORDER BY j.priority, j.run_at, j.id
        LIMIT in_limit
        FOR UPDATE SKIP LOCKED
    )
    UPDATE data.jobs j
       SET state       = 'running',
           attempts    = j.attempts + 1,
           leased_by   = in_worker,
           lease_until = now() + in_lease_for
      FROM picked
     WHERE j.id = picked.id
    RETURNING j.id, j.payload, j.attempts;
$$;

REVOKE EXECUTE ON FUNCTION api.claim_jobs(text, text, integer, interval) FROM PUBLIC;
```

The output columns are named `job_*` so that they cannot be confused with the
table's columns inside the function; with matching names, an unqualified
`attempts` would be ambiguous.

`SKIP LOCKED` ignores rows another transaction has locked instead of waiting
for them, so ten workers running this at once get ten disjoint batches.
Writing the selection as a `MATERIALIZED` CTE makes it run exactly once, and
the `UPDATE` then touches exactly the rows it locked.

Workers call it in autocommit mode (each call is its own short transaction),
do the work without holding any transaction open, and then report:

```sql
-- Done: only the worker that still holds the lease may complete the job
CREATE FUNCTION api.complete_job(in_job_id bigint, in_worker text)
RETURNS boolean
LANGUAGE sql
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
    UPDATE data.jobs j
       SET state = 'done', finished_at = now(), leased_by = NULL, lease_until = NULL, last_error = NULL
     WHERE j.id = in_job_id AND j.state = 'running' AND j.leased_by = in_worker
    RETURNING true;
$$;

-- Failed: retry with capped exponential backoff and jitter, or give up
CREATE FUNCTION api.fail_job(in_job_id bigint, in_worker text, in_error text)
RETURNS text                       -- new state: 'queued' (retry) or 'dead'; NULL if the lease was lost
LANGUAGE sql
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
    UPDATE data.jobs j
       SET state       = CASE WHEN j.attempts >= j.max_attempts THEN 'dead' ELSE 'queued' END,
           run_at      = now() + least(interval '1 hour',
                                       interval '10 seconds' * power(2, j.attempts - 1))
                                 * (0.5 + random() / 2),
           finished_at = CASE WHEN j.attempts >= j.max_attempts THEN now() END,
           last_error  = left(in_error, 2000),
           leased_by   = NULL,
           lease_until = NULL
     WHERE j.id = in_job_id AND j.state = 'running' AND j.leased_by = in_worker
    RETURNING j.state;
$$;

REVOKE EXECUTE ON FUNCTION api.complete_job(bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION api.fail_job(bigint, text, text) FROM PUBLIC;
GRANT USAGE ON SCHEMA api TO queue_worker;
GRANT EXECUTE ON FUNCTION api.claim_jobs(text, text, integer, interval),
                          api.complete_job(bigint, text),
                          api.fail_job(bigint, text, text) TO queue_worker;
```

Jitter (`0.5 + random() / 2`) spreads retries of jobs that failed together,
for example during an outage of the webhook receiver, so they do not all
return at the same second. A `NULL` result from `complete_job` or `fail_job`
means the lease expired and the job was given to someone else; the worker must
not assume its result was recorded.

A worker's loop, in SQL terms:

```sql
SELECT * FROM api.claim_jobs('render_pdf', 'worker-a:4711', 5);
-- ... render invoice 7 ...
SELECT api.complete_job(1, 'worker-a:4711');

-- The webhook job becomes due later; simulate that, then a failed delivery
UPDATE data.jobs SET run_at = now() WHERE queue = 'webhook';
SELECT * FROM api.claim_jobs('webhook', 'worker-b:815', 5);
SELECT api.fail_job(2, 'worker-b:815', 'HTTP 503 from receiver');

SELECT id, queue, state, attempts, run_at > now() AS backing_off, last_error FROM data.jobs ORDER BY id;
```

### Leases, heartbeats and crashed workers

A worker that dies leaves its jobs `running`. A periodic sweep returns jobs
whose lease ran out (or buries them if they used all attempts). Long jobs
extend their lease while they run, so the sweep leaves them alone.

```sql
CREATE FUNCTION api.extend_lease(in_job_id bigint, in_worker text, in_lease_for interval DEFAULT interval '5 minutes')
RETURNS boolean
LANGUAGE sql
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
    UPDATE data.jobs j SET lease_until = now() + in_lease_for
     WHERE j.id = in_job_id AND j.state = 'running' AND j.leased_by = in_worker
    RETURNING true;
$$;

CREATE FUNCTION private.requeue_expired_leases()
RETURNS integer
LANGUAGE sql
AS $$
    WITH expired AS (
        UPDATE data.jobs j
           SET state       = CASE WHEN j.attempts >= j.max_attempts THEN 'dead' ELSE 'queued' END,
               finished_at = CASE WHEN j.attempts >= j.max_attempts THEN now() END,
               last_error  = coalesce(j.last_error || '; ', '') || 'lease expired (worker ' || j.leased_by || ')',
               leased_by   = NULL,
               lease_until = NULL
         WHERE j.state = 'running' AND j.lease_until < now()
        RETURNING 1
    )
    SELECT count(*)::integer FROM expired;
$$;

REVOKE EXECUTE ON FUNCTION api.extend_lease(bigint, text, interval) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION private.requeue_expired_leases() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.extend_lease(bigint, text, interval) TO queue_worker;

-- A worker claims a job and disappears; once the lease is over, the sweep frees it
UPDATE data.jobs SET run_at = now() WHERE id = 2;      -- make the retried webhook due now
SELECT * FROM api.claim_jobs('webhook', 'worker-c:99', 1, in_lease_for => interval '1 millisecond');
SELECT pg_sleep(0.01);
SELECT private.requeue_expired_leases() AS requeued;
```

The lease must be longer than the slowest normal run of a job, or a healthy
job will be run twice. Run the sweep every minute from a scheduler.

### Held-lock processing

When the job is pure SQL in the same database, do the work in the claiming
transaction. If the worker dies, its session ends, the transaction rolls back
and the row is free again; nothing needs a lease.

```sql
CREATE TABLE data.invoice_totals (invoice_id bigint PRIMARY KEY, recalculated_at timestamptz NOT NULL);

SELECT api.enqueue_job('recalc_totals', '{"invoice_id": 7}');

BEGIN;
SELECT j.id, j.payload
FROM data.jobs j
WHERE j.queue = 'recalc_totals' AND j.state = 'queued' AND j.run_at <= now()
ORDER BY j.priority, j.run_at, j.id
LIMIT 1
FOR UPDATE SKIP LOCKED;

-- The work itself, in the same transaction
INSERT INTO data.invoice_totals (invoice_id, recalculated_at) VALUES (7, now())
ON CONFLICT (invoice_id) DO UPDATE SET recalculated_at = EXCLUDED.recalculated_at;

UPDATE data.jobs SET state = 'done', attempts = attempts + 1, finished_at = now()
WHERE queue = 'recalc_totals' AND state = 'queued' AND payload @> '{"invoice_id": 7}';
COMMIT;
```

A real worker keeps the claimed `id` from the `SELECT` and updates by it. A
failure inside such a transaction rolls back the attempt counter too, so count
failures somewhere that survives the rollback (a second transaction after the
error) or a poison job is retried forever.

### Ordering per key

When jobs for the same entity must not overlap (two webhooks for one invoice
in order), let a worker skip keys that another worker is busy with. A
transaction-level advisory lock on the key does that without extra tables:

```sql
SELECT j.id, j.payload
FROM data.jobs j
WHERE j.queue = 'webhook' AND j.state = 'queued' AND j.run_at <= now()
  AND pg_try_advisory_xact_lock(hashtextextended('webhook:' || (j.payload->>'invoice_id'), 0))
ORDER BY j.run_at, j.id
LIMIT 1
FOR UPDATE SKIP LOCKED;
```

The advisory lock is taken for every row the condition is evaluated on, not
only the row returned, and held until the transaction ends; use this with the
held-lock style and short transactions. Strict sequence also requires that a
later job for the key not start while an earlier one is still queued for a
retry; check for an older queued job with the same key in the same query when
that matters.

## Waking Workers: LISTEN/NOTIFY

Polling every second is simple and robust. To react faster without polling
harder, send a notification when jobs are enqueued and let idle workers wait
on it, still polling at a slow interval as a safety net.

```sql
-- One notification per INSERT statement and queue, not one per row
CREATE FUNCTION private.jobs_notify()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    PERFORM pg_notify('jobs_' || n.queue, '')
    FROM (SELECT DISTINCT queue FROM new_jobs) AS n;
    RETURN NULL;
END;
$$;

CREATE TRIGGER jobs_ai_notify_trg
    AFTER INSERT ON data.jobs
    REFERENCING NEW TABLE AS new_jobs
    FOR EACH STATEMENT EXECUTE FUNCTION private.jobs_notify();

LISTEN jobs_render_pdf;
SELECT api.enqueue_job('render_pdf', '{"invoice_id": 8}');
UNLISTEN *;
```

What the notification mechanism guarantees and what it does not:

- Notifications are sent only if the transaction commits, at commit, and
  arrive in commit order. A listener that is inside a transaction receives them
  after that transaction ends.
- Identical channel and payload sent several times in one transaction arrive
  once.
- Nothing is stored for sessions that are not listening at that moment. A
  worker that reconnects must poll once before relying on notifications.
- The payload must be shorter than 8000 bytes by default; send ids, not data.
- Undelivered notifications wait in a queue of 8 GB by default (configurable
  with `max_notify_queue_pages` since PostgreSQL 17). A listener that stays in
  a long transaction stops the queue from being cleaned up; when it is full,
  `NOTIFY` fails at commit. `pg_notification_queue_usage()` shows the fill level.
- `LISTEN` needs a session that stays on one server connection: connect
  workers directly or through a session-mode pool, not through a
  transaction-mode pooler.
- A transaction that ran `NOTIFY` cannot be prepared for two-phase commit.

On the client side the worker issues `LISTEN jobs_render_pdf` once, then
waits on the connection's socket (most drivers expose a "wait for
notification" call with a timeout), and on wake-up or timeout calls
`claim_jobs` until it returns no rows.

## Delayed and Recurring Jobs

A delayed job is a job with `run_at` in the future; the claim query ignores it
until then. Recurring jobs need a scheduler that enqueues them. With the
`pg_cron` extension, each schedule runs a statement in the database named by
`cron.database_name` (or, in newer pg_cron versions, a database given to
`cron.schedule_in_database()`):

```sql
-- Nightly statement job at 02:30
SELECT cron.schedule('nightly-statements', '30 2 * * *',
    $$SELECT api.enqueue_job('render_statements', jsonb_build_object('for_day', current_date - 1),
                             in_dedupe_key => 'statements:' || (current_date - 1))$$);

-- The lease sweep, every minute
SELECT cron.schedule('requeue-expired-leases', '* * * * *',
    $$SELECT private.requeue_expired_leases()$$);
```

The dedupe key makes the schedule safe to fire twice (failover, manual run).
Without pg_cron, any external scheduler can call the same statements.

## Dead Jobs, Replay and Cleanup

```sql
-- Put a dead job back in the queue after fixing the cause
CREATE FUNCTION api.replay_job(in_job_id bigint, in_extra_attempts integer DEFAULT 3)
RETURNS boolean
LANGUAGE sql
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
    UPDATE data.jobs j
       SET state = 'queued', run_at = now(), finished_at = NULL,
           max_attempts = j.attempts + in_extra_attempts
     WHERE j.id = in_job_id AND j.state = 'dead'
    RETURNING true;
$$;

REVOKE EXECUTE ON FUNCTION api.replay_job(bigint, integer) FROM PUBLIC;

-- Finished jobs: delete in batches so no single statement holds many row locks
-- or creates a burst of dead tuples. Repeat until it returns 0.
CREATE FUNCTION private.purge_finished_jobs(in_older_than interval DEFAULT interval '7 days',
                                            in_batch integer DEFAULT 10000)
RETURNS integer
LANGUAGE sql
AS $$
    WITH doomed AS (
        SELECT j.id FROM data.jobs j
        WHERE j.state = 'done' AND j.finished_at < now() - in_older_than
        LIMIT in_batch
    ), gone AS (
        DELETE FROM data.jobs j USING doomed WHERE j.id = doomed.id RETURNING 1
    )
    SELECT count(*)::integer FROM gone;
$$;

REVOKE EXECUTE ON FUNCTION private.purge_finished_jobs(interval, integer) FROM PUBLIC;

UPDATE data.jobs SET state = 'dead', finished_at = now() WHERE id = 2;
SELECT api.replay_job(2);
SELECT private.purge_finished_jobs(interval '0 seconds');
```

At high volume, deleting rows one batch at a time becomes the bottleneck.
Move finished jobs to a separate history table range-partitioned by
`finished_at` and drop whole partitions instead, or keep the live table small
and `DELETE` finished rows right in `complete_job`.

## Monitoring

```sql
CREATE VIEW private.queue_health AS
SELECT j.queue,
       count(*) FILTER (WHERE j.state = 'queued' AND j.run_at <= now()) AS ready,
       count(*) FILTER (WHERE j.state = 'queued' AND j.run_at > now())  AS scheduled,
       count(*) FILTER (WHERE j.state = 'running')                      AS running,
       count(*) FILTER (WHERE j.state = 'running' AND j.lease_until < now()) AS lease_expired,
       count(*) FILTER (WHERE j.state = 'dead')                         AS dead,
       max(now() - j.run_at) FILTER (WHERE j.state = 'queued' AND j.run_at <= now()) AS oldest_ready_age
FROM data.jobs j
GROUP BY j.queue;

SELECT * FROM private.queue_health ORDER BY queue;

-- Is the table keeping up with vacuum?
SELECT relname, n_live_tup, n_dead_tup, last_autovacuum, autovacuum_count
FROM pg_stat_user_tables
WHERE relid = 'data.jobs'::regclass;
```

Alert on `oldest_ready_age` (workers too slow or down), on a growing `dead`
count, and on `n_dead_tup` far above `n_live_tup` (vacuum blocked, often by a
long transaction; see [vacuum-maintenance.md](vacuum-maintenance.md)).

## When to Move Off PostgreSQL

Signs that the queue has outgrown a table:

- Claim queries slow down because the index fills with dead entries faster
  than vacuum removes them, even after tuning.
- Several services need the same events, each at its own pace (that is a log
  or pub/sub, not a work queue).
- The queue's write volume dominates WAL and replication traffic.

A common middle ground keeps the transactional part in PostgreSQL: the
business transaction writes an outbox row, and a relay process publishes
outbox rows to the broker and marks them sent. The broker then handles fan-out
while delivery stays tied to the commit. Logical decoding of the outbox table
(see [replication-ha.md](replication-ha.md)) can replace the relay's polling.
