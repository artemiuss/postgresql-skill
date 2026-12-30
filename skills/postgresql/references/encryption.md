# Encryption and Protecting Sensitive Data

Which layer of encryption protects against what, how to use pgcrypto for
selected columns without leaking keys, and how to configure TLS and password
storage. Access rules: [row-level-security.md](row-level-security.md),
[schema-architecture.md](schema-architecture.md); access logging:
[audit-logging.md](audit-logging.md).

## Pick the Layer by the Threat

| Threat | Protection | Notes |
|---|---|---|
| Traffic sniffed or redirected | TLS with `sslmode=verify-full` on clients | `require` encrypts but does not prove who the server is |
| Stolen disks, snapshots, backups | Storage or filesystem encryption (LUKS, cloud volume encryption), encrypted backups | Core PostgreSQL has no transparent data encryption (TDE); some vendor builds add it |
| Database reads by people who should not see some columns (support staff, analysts, a leaked read replica) | Column encryption, with keys the database does not keep | pgcrypto in SQL, or encryption in the application |
| Compromised database server or superuser | Encrypt and decrypt only in the application (envelope encryption with a KMS) | With pgcrypto the key and plaintext pass through server memory, statements and possibly logs |
| Password database leaked | Slow salted hashes: SCRAM for database roles, bcrypt/Argon2 for application users | Never reversible encryption |
| Non-production copies | Masking or synthetic data before the copy leaves production | Encryption does not help once keys are shared with test systems |

Column encryption has real costs: encrypted columns cannot be range-queried,
sorted, or indexed meaningfully, and constraints cannot see the plaintext.
Encrypt the few columns that need it (national IDs, bank details, health
data), not whole tables.

## pgcrypto Essentials

`CREATE EXTENSION pgcrypto` installs the functions, usually in `public`.
Inside routines with a pinned `search_path`, call them schema-qualified
(`public.pgp_sym_encrypt`), or the call fails with "function does not exist".

| Need | Function | Remarks |
|---|---|---|
| Encrypt a value with a secret | `pgp_sym_encrypt(text, key [, options])` | Random session key per call, integrity check; output differs every time |
| Decrypt | `pgp_sym_decrypt(bytea, key)` | Fails with an error on a wrong key or tampered data |
| Encrypt for a public key | `pgp_pub_encrypt` / `pgp_pub_decrypt` | Writers need only the public key; readers hold the private key |
| Keyed hash for lookups | `hmac(data, key, 'sha256')` | Deterministic: equal inputs give equal outputs |
| Plain hash | `digest(data, 'sha256')` | Not for secrets that can be guessed (IDs, phone numbers): brute force is trivial |
| Password hash | `crypt(password, gen_salt('bf', 12))` | bcrypt; only the first 72 bytes count. `sha256crypt` / `sha512crypt` salts since 18 |
| Random bytes | `gen_random_bytes(n)` | Up to 1024 bytes per call |

Avoid the raw `encrypt()` / `decrypt()` functions: without an explicit IV
they produce equal ciphertext for equal input, and they have no integrity
check. In 18, `pgcrypto.builtin_crypto_enabled` can switch off pgcrypto's
own implementations (`crypt`, `gen_salt`) on FIPS-mode systems.

`pgp_sym_encrypt` and `gen_salt` are volatile, so wrappers around them must
not be declared `IMMUTABLE` or `STABLE`: the planner could evaluate them once
and reuse the result for many rows.

## Column Encryption with pgcrypto

### Where the Key Lives

The key must not be stored where database readers can find it:

- **Not in a table** next to the data, and not in a function body.
- **Not in `ALTER ROLE ... SET` or `ALTER DATABASE ... SET`**: those values
  are stored in `pg_db_role_setting`, which every role can read.
- **Not in `postgresql.conf`** custom settings: `SHOW` and `pg_settings` expose
  them to every session.
- **Pass it per call** as a parameter from the application, which fetches it
  from a secret manager or KMS. Bind it as a query parameter, never splice it
  into SQL text.

Even then, the key appears in the server's memory and can reach the logs:
`log_statement = 'all'` or `'mod'` logs parameter values, failing statements
are logged with their text, and `auto_explain` or `log_min_duration_statement`
may log them too. Keep statement logging off for roles that pass keys
(`ALTER ROLE ... SET log_statement = 'none'`, which needs superuser), and
treat database logs as sensitive.

### Example: Encrypted Columns with a Searchable Index

```sql
CREATE EXTENSION IF NOT EXISTS pgcrypto;     -- in schema public

CREATE TABLE data.payees (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    display_name  text NOT NULL,
    iban_enc      bytea NOT NULL,           -- pgp_sym_encrypt(iban, data key)
    iban_lookup   bytea NOT NULL,           -- hmac(normalized iban, lookup key)
    iban_last4    text NOT NULL,            -- for display without decryption
    key_version   smallint NOT NULL
);
CREATE UNIQUE INDEX payees_iban_lookup_key ON data.payees (iban_lookup);

CREATE FUNCTION private.normalize_iban(in_iban text)
RETURNS text
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT upper(replace(in_iban, ' ', ''));
$$;

CREATE FUNCTION api.add_payee(in_name text, in_iban text,
                              in_data_key text, in_lookup_key text, in_key_version smallint)
RETURNS bigint
LANGUAGE sql
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
    INSERT INTO data.payees (display_name, iban_enc, iban_lookup, iban_last4, key_version)
    VALUES (in_name,
            public.pgp_sym_encrypt(private.normalize_iban(in_iban), in_data_key, 'cipher-algo=aes256'),
            public.hmac(private.normalize_iban(in_iban), in_lookup_key, 'sha256'),
            right(private.normalize_iban(in_iban), 4),
            in_key_version)
    RETURNING id;
$$;

CREATE FUNCTION api.find_payee_by_iban(in_iban text, in_lookup_key text)
RETURNS TABLE (id bigint, display_name text, iban_last4 text)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
    SELECT p.id, p.display_name, p.iban_last4
    FROM data.payees p
    WHERE p.iban_lookup = public.hmac(private.normalize_iban(in_iban), in_lookup_key, 'sha256');
$$;

CREATE FUNCTION api.reveal_iban(in_payee_id bigint, in_data_key text)
RETURNS text
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
    SELECT public.pgp_sym_decrypt(p.iban_enc, in_data_key)
    FROM data.payees p
    WHERE p.id = in_payee_id;
$$;

REVOKE EXECUTE ON FUNCTION api.add_payee(text, text, text, text, smallint),
                          api.find_payee_by_iban(text, text),
                          api.reveal_iban(bigint, text) FROM PUBLIC;

-- What the application does, with keys bound as parameters ($3, $4 ...)
SELECT api.add_payee('Harbour Supplies Ltd', 'GB33 BUKB 2020 1555 5555 55',
                     'demo-data-key-v1', 'demo-lookup-key', 1::smallint);
SELECT * FROM api.find_payee_by_iban('gb33bukb20201555555555', 'demo-lookup-key');
SELECT api.reveal_iban(1, 'demo-data-key-v1');
```

Notes on the design:

- The **lookup column** is an HMAC with its own key, so equality search and
  uniqueness work without decrypting. It reveals which rows share a value; do
  not add one for low-cardinality data (a blood group, a country) where that
  leaks the value itself. A plain unkeyed hash would let anyone with read
  access test guesses.
- **Display fragments** (`iban_last4`) avoid decrypting for lists.
- **`key_version`** says which key encrypted the row, so keys can be rotated.
- Functions that only read are `STABLE`; anything that writes, including
  access logging, belongs in a `VOLATILE` function: a `STABLE` function
  cannot run `INSERT`.
- `reveal_iban` is the one place plaintext leaves the database. Grant it to
  a narrow role, and log calls if required (a separate `VOLATILE` routine that
  inserts into an access log and then decrypts).

### Rotating Keys

Re-encrypt rows still on the old version in batches, committing between
batches ([bulk-operations.md](bulk-operations.md)). Reads during rotation
pick the key by `key_version`.

```sql
CREATE PROCEDURE private.reencrypt_payees(in_old_key text, in_new_key text,
                                          in_new_version smallint, in_batch integer DEFAULT 1000)
LANGUAGE plpgsql
-- No SET clause: a procedure with SET options cannot COMMIT. Every name
-- below is schema-qualified instead
AS $$
DECLARE
    l_done integer;
BEGIN
    LOOP
        UPDATE data.payees p
        SET iban_enc = public.pgp_sym_encrypt(public.pgp_sym_decrypt(p.iban_enc, in_old_key),
                                              in_new_key, 'cipher-algo=aes256'),
            key_version = in_new_version
        WHERE p.id IN (SELECT id FROM data.payees
                       WHERE key_version <> in_new_version
                       ORDER BY id LIMIT in_batch
                       FOR UPDATE SKIP LOCKED);
        GET DIAGNOSTICS l_done = ROW_COUNT;
        EXIT WHEN l_done = 0;
        COMMIT;
    END LOOP;
END;
$$;

CALL private.reencrypt_payees('demo-data-key-v1', 'demo-data-key-v2', 2::smallint);
SELECT api.reveal_iban(1, 'demo-data-key-v2');
```

Rotating the lookup key means recomputing every HMAC, which needs the
plaintext; plan it as a full re-encryption.

**Envelope encryption** makes rotation cheap: each row (or tenant) gets a
random data key, stored only in wrapped (encrypted) form; a master key in a
KMS wraps and unwraps data keys. Rotating the master key re-wraps the small
data keys, not the data. Doing this in the application keeps both the master
key and plaintext away from the database server entirely.

### Crypto-Shredding

To make one person's data unreadable everywhere at once, including in backups
and append-only logs ([event-sourcing.md](event-sourcing.md)), encrypt it
with a key that belongs to that person, and delete the key on an erasure
request. Keys are themselves stored wrapped with a master key that the
application passes in.

```sql
CREATE TABLE private.subject_keys (
    subject_id  bigint PRIMARY KEY,
    wrapped_key bytea NOT NULL          -- pgp_sym_encrypt(hex data key, master key)
);

-- Create a subject's key (application supplies the master key)
INSERT INTO private.subject_keys (subject_id, wrapped_key)
SELECT 501, public.pgp_sym_encrypt(encode(public.gen_random_bytes(32), 'hex'), 'demo-master-key');

-- Encrypt a value for that subject
SELECT public.pgp_sym_encrypt('Flat 4, 12 Dock Road',
           public.pgp_sym_decrypt(k.wrapped_key, 'demo-master-key')) AS address_enc
FROM private.subject_keys k
WHERE k.subject_id = 501;

-- Erasure: without the key, every ciphertext for subject 501 is noise
DELETE FROM private.subject_keys WHERE subject_id = 501;
```

Backups still contain the key until they expire, so the erasure is complete
only after the backup retention period; document that.

## Passwords

**Database roles**: `password_encryption = scram-sha-256` (the default since
14) and `scram-sha-256` in `pg_hba.conf`. MD5 password hashes are deprecated;
PostgreSQL 18 warns when they are set or used (`md5_password_warnings`).
Find roles still on MD5:

```sql
SELECT rolname FROM pg_authid WHERE rolpassword LIKE 'md5%';
```

Set passwords from a client that hashes them before sending (psql's
`\password`, or drivers' password-change helpers), so the plaintext never
appears in `ALTER ROLE` statements or the logs.

**Application users**: hashing in the application with Argon2id or bcrypt is
preferable, because the plaintext then never reaches the database. If it must
happen in SQL, use bcrypt with a cost of 12 or more, and compare in the same
call:

```sql
CREATE TABLE data.portal_logins (
    login_name    text PRIMARY KEY,
    password_hash text NOT NULL
);

INSERT INTO data.portal_logins
VALUES ('dock.office', public.crypt('correct horse battery', public.gen_salt('bf', 12)));

SELECT password_hash = public.crypt('correct horse battery', password_hash) AS ok
FROM data.portal_logins
WHERE login_name = 'dock.office';
```

## TLS

Server side (`postgresql.conf`), certificate and key files readable only by
the server's OS user:

```ini
ssl = on
ssl_cert_file = 'server.crt'
ssl_key_file = 'server.key'
ssl_ca_file = 'root.crt'                # only to verify client certificates
ssl_min_protocol_version = 'TLSv1.2'    # the default since 13; TLSv1.3 if all clients support it
```

`pg_hba.conf` decides whether TLS is mandatory: `hostssl` lines accept only
encrypted connections, `hostnossl` only unencrypted ones, `host` both. Put
`hostssl` lines for remote clients and do not add `host` lines that would
match them without TLS. Client certificates authenticate with the `cert`
method, or add `clientcert=verify-full` to another method.

Client side, the `sslmode` decides what is checked:

| `sslmode` | Encrypted | Server identity checked |
|---|---|---|
| `disable` | No | No |
| `allow`, `prefer` (libpq default) | If the server offers it | No |
| `require` | Yes | No (unless a root certificate file is present, then as `verify-ca`) |
| `verify-ca` | Yes | Certificate chains to a trusted CA |
| `verify-full` | Yes | CA, and the host name matches the certificate |

Use `verify-full` with `sslrootcert` pointing at your CA, or
`sslrootcert=system` (libpq 16+) for publicly trusted certificates. libpq 17
adds `sslnegotiation=direct`, which starts TLS immediately and saves a round
trip, against servers that are also 17+.

```sql
-- Is this session encrypted, and with what?
SELECT ssl, version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid();

-- Client sessions without TLS
SELECT a.usename, a.client_addr, a.application_name
FROM pg_stat_activity a
JOIN pg_stat_ssl s USING (pid)
WHERE a.backend_type = 'client backend' AND a.client_addr IS NOT NULL AND NOT s.ssl;
```

## Masking

- **For users who may see a record but not every field**, expose a view or
  API routine that returns masked values, and grant that instead of the
  table. Masking in a view is presentation, not protection, if the same role
  can also read the table.
- **For non-production copies**, replace sensitive values before the data
  leaves production (a masked `pg_dump` from a sanitizing view or script), or
  generate synthetic data. The PostgreSQL Anonymizer extension (`anon`)
  implements declarative masking rules, static and dynamic.

```sql
CREATE FUNCTION private.mask_tail(in_value text, in_visible integer DEFAULT 4)
RETURNS text
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT repeat('•', greatest(char_length(in_value) - in_visible, 0)) || right(in_value, in_visible);
$$;

CREATE VIEW api.payee_list AS
SELECT id, display_name, '•••• •••• ' || iban_last4 AS iban_hint
FROM data.payees;

SELECT * FROM api.payee_list;
SELECT private.mask_tail('+44 20 7946 0958');   -- ••••••••••••0958
```

A view reads its tables with the view owner's privileges, but functions it
calls are checked against the querying user: grant `EXECUTE` on masking
functions to the roles that use the view.
