---
title: MVCC Transactions and Concurrency
description: Transaction isolation levels, XID wraparound prevention, serialization errors, and long-transaction impact
tags: postgres, mvcc, transactions, isolation, xid-wraparound, concurrency, serialization
---

# MVCC Transactions and Concurrency

## Transaction Isolation Levels

- **READ UNCOMMITTED** — treated as READ COMMITTED in PostgreSQL; no dirty reads ever.
- **READ COMMITTED** (default): new snapshot per statement; can see different data within same tx.
- **REPEATABLE READ**: snapshot at first query; can cause serialization errors on write conflicts.
- **SERIALIZABLE**: strongest; transactions appear serial; requires retry logic in app code.

Readers never block writers; writers never block readers (only writer-writer conflicts on same row). No lock escalation — row locks never degrade to table locks.

## XID Wraparound

32-bit transaction IDs wrap at ~2 billion (2^31). VACUUM freezes old rows (`VACUUM FREEZE`: all rows), marking them visible to every transaction; since 9.4 this sets a flag bit in the row header instead of overwriting the XID with FrozenTransactionId (2). Without freeze: after wraparound, old rows appear "in the future" and become **invisible**. Data physically exists but is invisible to all queries — looks like total data loss. PostgreSQL refuses to start new XID-consuming transactions before that can happen. XID wraparound should be avoided at all cost.

Defenses by age of the oldest unfrozen XID: anti-wraparound autovacuum at `autovacuum_freeze_max_age` (200M), failsafe VACUUM that skips index cleanup and cost delays at `vacuum_failsafe_age` (1.6B, 14+), warnings 40M XIDs before wraparound (100M from 19), and below 3M remaining the server refuses commands that assign new XIDs. Recovery: run `VACUUM` in the affected database as a superuser; single-user mode is no longer needed or advisable. On large databases it can take hours. **Never disable autovacuum** — it's your protection against wraparound.

## XID Age Monitoring

```sql
SELECT datname, age(datfrozenxid),
  ROUND(100.0 * age(datfrozenxid) / 2147483648, 2) AS pct
FROM pg_database ORDER BY age(datfrozenxid) DESC;
```

## Long Transaction Impact

A single long-running transaction blocks VACUUM from removing dead tuples across the **entire database**. Causes table bloat, increased disk, slower queries, cache pollution. `idle_in_transaction` connections are the #1 operational MVCC issue. Set `idle_in_transaction_session_timeout` (30s–5min). Dead tuples waste I/O on seq scans and cause useless heap lookups from indexes.

## Serialization Errors

Apps **must** handle SQLSTATE `40001` ("could not serialize access", only in REPEATABLE READ and SERIALIZABLE) and `40P01` (deadlock detected, any level) by retrying the whole transaction. Smaller, faster transactions reduce conflict frequency.
