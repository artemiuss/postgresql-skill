# JSONB

When a `jsonb` column is the right tool, how to index and query it, how to
validate and change it, and where it gets slow. Type choices in general:
[data-types.md](data-types.md); index types: [indexes-constraints.md](indexes-constraints.md).

## Decide First

Put a value in a regular column when any of these hold; otherwise `jsonb` is
fine:

- it is present in (almost) every row and its shape is known;
- it needs a foreign key, a unique constraint or `NOT NULL`;
- it is filtered, joined, grouped or summed in hot queries;
- it is updated often on its own, independently of the rest of the document.

Good `jsonb` cases: attributes that vary by category, sparse optional
settings, payloads received from other systems and kept as evidence, event
bodies, per-tenant custom fields.

What you give up compared with columns:

| | Columns | `jsonb` keys |
|---|---|---|
| Planner statistics | Per column | None, unless an expression index or (14+) `CREATE STATISTICS` on the expression exists |
| Integrity | Types, `NOT NULL`, FK, `UNIQUE` | Only what `CHECK` constraints and triggers add |
| Storage | Names in the catalog | Key names stored again in every row |
| Updates | One column rewritten | The whole document rewritten, including its TOAST chunks |

`json` versus `jsonb`: `json` stores the text as given (whitespace, key order,
duplicate keys) and reparses it on every access; `jsonb` stores a parsed
binary form, keeps the last of duplicate keys, and is the one with operators
and index support. Use `json` only to keep a payload byte-for-byte.

## A Hybrid Table

Known, queried fields as columns; the variable part as one `jsonb` column with
a non-null default, so code never has to handle both `NULL` and `{}`.

```sql
CREATE TABLE data.agencies (
    id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code text NOT NULL UNIQUE,
    name text NOT NULL
);

CREATE TABLE data.listings (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind        text NOT NULL,                       -- 'flat', 'house', 'plot'
    city        text NOT NULL,
    price       numeric(12,2) NOT NULL,
    features    jsonb NOT NULL DEFAULT '{}',
    listed_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT listings_features_object_ck CHECK (jsonb_typeof(features) = 'object')
);

INSERT INTO data.agencies (code, name) VALUES ('NHS', 'Northside Homes'), ('LAKE', 'Lakeview Realty');

INSERT INTO data.listings (kind, city, price, features) VALUES
('flat',  'Bergen', 315000, '{"rooms": 3, "floor": 4, "lift": true,
                              "amenities": ["balcony", "storage"], "agency": "NHS",
                              "area": {"living_m2": 78, "balcony_m2": 6}}'),
('house', 'Bergen', 690000, '{"rooms": 6, "garden_m2": 420,
                              "amenities": ["garage", "sauna"], "agency": "LAKE",
                              "area": {"living_m2": 182}}'),
('plot',  'Voss',    89000, '{"zoning": "residential", "slope_pct": 12}'),
('flat',  'Voss',   198000, '{"rooms": 2, "floor": 1, "lift": false,
                              "amenities": ["storage"], "agency": "NHS", "energy": null}');
```

## Reading Values

| Expression | Returns | Note |
|---|---|---|
| `features -> 'area'` | `jsonb` | Keeps the JSON type |
| `features ->> 'rooms'` | `text` | Cast to compare numerically: `(features ->> 'rooms')::int` |
| `features #> '{area,living_m2}'` / `#>>` | `jsonb` / `text` | Path as a text array |
| `features['area']['living_m2']` | `jsonb` | Subscripts, 14+ |
| `features -> 'amenities' -> 0` | `jsonb` | Array element, 0-based; negative counts from the end |

SQL `NULL` and JSON `null` differ. A missing key and a key holding `null` both
give SQL `NULL` through `->>`, but `->` returns the JSON value `null` for the
latter:

```sql
SELECT id,
       features ->> 'energy'           AS energy_text,     -- NULL for every row
       features ? 'energy'             AS has_key,         -- true only for row 4
       jsonb_typeof(features -> 'energy') AS json_type     -- 'null' for row 4, SQL NULL elsewhere
FROM data.listings;
```

## Filtering

Prefer the operators: they are what GIN indexes support.

| Need | Operator | Example |
|---|---|---|
| Document contains this fragment | `@>` | `features @> '{"lift": true}'` |
| Array contains an element | `@>` | `features @> '{"amenities": ["sauna"]}'` |
| Key exists at the top level | `?`, `?\|`, `?&` | `features ?& array['rooms', 'floor']` |
| JSON path matches anything | `@?` | `features @? '$.area.living_m2 ? (@ > 100)'` |
| JSON path predicate is true | `@@` | `features @@ '$.rooms >= 3'` |

```sql
-- Flats with a lift and a balcony
SELECT id, city FROM data.listings
WHERE kind = 'flat'
  AND features @> '{"lift": true, "amenities": ["balcony"]}';

-- Numeric comparison inside the document; the path compares JSON numbers,
-- so no cast is needed, and a string "100" does not match
SELECT id FROM data.listings
WHERE features @? '$.area.living_m2 ? (@ >= 100)';

-- Either key present
SELECT id FROM data.listings WHERE features ?| array['garden_m2', 'balcony_m2'];
```

`@>` matches structure: `'{"amenities": ["sauna"]}'` matches any array that
includes `"sauna"`, and `'{"area": {}}'` matches any document with an `area`
object.

## Indexes

| Query uses | Index | Notes |
|---|---|---|
| `@>`, `@?`, `@@` only | `GIN (col jsonb_path_ops)` | Smaller and usually faster than the default class. Indexes values, not keys: a search for an empty object or array (`'{"area": {}}'`) has to scan the whole index |
| Also `?`, `?\|`, `?&` | `GIN (col)` (`jsonb_ops`, the default) | Indexes keys and values |
| `->>` with `=`, `<`, `ORDER BY` on one key | B-tree on that exact expression, with the cast the query uses | Gives the planner statistics for the key too |
| `->>` with `LIKE 'abc%'` | B-tree with `text_pattern_ops` (or the C collation) | |
| `jsonb_path_exists()`, `JSON_EXISTS()`, `jsonb_extract_path_text()` | No index | Rewrite with `@?`, `@@` or `->>` |

```sql
CREATE INDEX listings_features_gin ON data.listings USING gin (features jsonb_path_ops);

-- One hot key, compared as a number
CREATE INDEX listings_rooms_idx ON data.listings (((features ->> 'rooms')::int));

-- Partial: only listings handled by an agency
CREATE INDEX listings_agency_idx ON data.listings ((features ->> 'agency'))
    WHERE features ? 'agency';

ANALYZE data.listings;

-- Four rows are cheaper to scan than to look up, so hide the sequential scan
-- to see that the index matches (diagnosis only): same expression, same cast
BEGIN;
SET LOCAL enable_seqscan = off;
EXPLAIN (COSTS OFF)
SELECT id FROM data.listings WHERE (features ->> 'rooms')::int >= 3;
ROLLBACK;
```

Index-matching rules:

- An expression index serves only the same expression. An index on
  `features #>> '{agency}'` is not used for `features ->> 'agency'`.
- A partial index is used only when the planner can prove the query's
  `WHERE` implies the index predicate. Repeat the predicate literally
  (`AND features ? 'agency'`); it cannot reason about `LIKE` patterns or
  values inside the document.
- On small tables the planner rightly prefers a sequential scan; test plans
  on realistic row counts.

## Joining on Values Inside a Document

A key that points to another table is a relationship without a foreign key.
Joining on it works, but the join needs the extracted value in the same type
as the other side, and an index on the expression:

```sql
-- data.agencies.code is text, so ->> matches without a cast. For a bigint key
-- cast explicitly: (features ->> 'agency_id')::bigint = a.id
SELECT l.id, l.city, a.name AS agency
FROM data.listings l
JOIN data.agencies a ON a.code = l.features ->> 'agency'
WHERE l.features ? 'agency';

-- Documents that reference an agency that does not exist
SELECT l.id, l.features ->> 'agency' AS dangling_code
FROM data.listings l
WHERE l.features ? 'agency'
  AND NOT EXISTS (SELECT 1 FROM data.agencies a WHERE a.code = l.features ->> 'agency');
```

If the join is frequent or the reference must stay valid, promote the key to
a real column with a foreign key (see [Promoting a Key](#promoting-a-key)). A
cast that fails on one malformed document (`'abc'::bigint`) fails the whole
query; validate the type with a `CHECK` first.

## Arrays and Sets

```sql
-- One row per amenity
SELECT l.id, a.amenity
FROM data.listings l
CROSS JOIN LATERAL jsonb_array_elements_text(l.features -> 'amenities') AS a(amenity);

-- Amenity counts across listings
SELECT a.amenity, count(*) AS listings
FROM data.listings l
CROSS JOIN LATERAL jsonb_array_elements_text(l.features -> 'amenities') AS a(amenity)
GROUP BY a.amenity
ORDER BY listings DESC, a.amenity;

-- Key/value pairs of the top level
SELECT l.id, kv.key, jsonb_typeof(kv.value) AS type
FROM data.listings l
CROSS JOIN LATERAL jsonb_each(l.features) AS kv
WHERE l.id = 1;
```

`jsonb_array_elements*` on a non-array value raises an error; on SQL `NULL`
(missing key) it returns no rows, so the `LATERAL` join drops the listing.
Use `LEFT JOIN LATERAL ... ON true` to keep it.

## Building JSON

```sql
-- One object per row; NULL SQL values become JSON null
SELECT jsonb_build_object('id', id, 'city', city, 'price', price, 'rooms', features -> 'rooms')
FROM data.listings
WHERE kind = 'flat';

-- Nested result: each city with its listings as an array
SELECT city,
       jsonb_agg(jsonb_build_object('id', id, 'price', price) ORDER BY price) AS listings
FROM data.listings
GROUP BY city;

-- Row to object, without null members
SELECT jsonb_strip_nulls(to_jsonb(a)) FROM data.agencies a;
```

## SQL/JSON Standard Syntax (16+, 17+)

- 16+: `IS JSON [OBJECT | ARRAY | SCALAR]` tests text without casting it, and
  `JSON_OBJECT`, `JSON_ARRAY`, `JSON_OBJECTAGG`, `JSON_ARRAYAGG` build values.
- 17+: `JSON_VALUE`, `JSON_QUERY`, `JSON_EXISTS` and `JSON_TABLE`. They read
  like the standard and handle errors with `ON ERROR` / `ON EMPTY` clauses,
  but they are functions: no index support in `WHERE`.

```sql
-- Raw webhook bodies, validated and shredded into rows
CREATE TABLE data.portal_imports (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now(),
    body        text NOT NULL
);
INSERT INTO data.portal_imports (body) VALUES
('{"portal": "finn", "ads": [{"ref": "A1", "price": "250000", "rooms": 2},
                             {"ref": "A2", "price": "410000"}]}'),
('{"portal": "finn", "ads": [');                         -- truncated upload

SELECT id, body IS JSON OBJECT AS well_formed FROM data.portal_imports;

SELECT i.id,
       JSON_VALUE(i.body::jsonb, '$.portal')            AS portal,
       ad.ref, ad.price, ad.rooms
FROM data.portal_imports i,
     JSON_TABLE(i.body::jsonb, '$.ads[*]'
         COLUMNS (ref   text          PATH '$.ref',
                  price numeric(12,2) PATH '$.price',
                  rooms int           PATH '$.rooms' DEFAULT 0 ON EMPTY)) AS ad
WHERE i.body IS JSON OBJECT;
```

## Validation

`CHECK` constraints on `jsonb` follow the usual rule: `NULL` passes. A missing
key yields `NULL` from `->` and `->>`, so require keys explicitly.

```sql
ALTER TABLE data.listings
    ADD CONSTRAINT listings_rooms_ck CHECK (
        CASE WHEN NOT features ? 'rooms' THEN true
             WHEN jsonb_typeof(features -> 'rooms') <> 'number' THEN false
             ELSE (features ->> 'rooms')::numeric BETWEEN 1 AND 50
        END),
    ADD CONSTRAINT listings_amenities_ck CHECK (
        NOT features ? 'amenities'
        OR jsonb_typeof(features -> 'amenities') = 'array'),
    ADD CONSTRAINT listings_flat_needs_floor_ck CHECK (
        kind <> 'flat' OR features ? 'floor');
```

Test the type before casting, and do it with `CASE`: SQL does not promise
that `AND`/`OR` operands are evaluated left to right, so
`jsonb_typeof(...) = 'number' AND (...)::numeric > 0` may still try to cast a
string.

Longer rules belong in an `IMMUTABLE` function used by the `CHECK`. The
function must really be immutable: a `CHECK` that reads other tables is not
rechecked when those tables change, so use a trigger for that.

For full JSON Schema validation, the third-party `pg_jsonschema` extension
provides `jsonb_matches_schema(schema json, instance jsonb)`. It is not part
of PostgreSQL and not offered by every managed service. The function is
`STRICT`: a `NULL` schema returns `NULL`, which a `CHECK` accepts.

```sql
CREATE EXTENSION IF NOT EXISTS pg_jsonschema;

ALTER TABLE data.portal_imports
    ADD COLUMN parsed jsonb
    CONSTRAINT portal_imports_parsed_schema_ck CHECK (
        parsed IS NULL OR jsonb_matches_schema(
            '{"type": "object", "required": ["portal", "ads"],
              "properties": {"portal": {"type": "string"},
                             "ads": {"type": "array"}}}'::json,
            parsed));
```

## Changing Documents

| Change | Expression | Pitfall |
|---|---|---|
| Merge top-level keys | `features \|\| '{"lift": true}'` | Shallow: a nested object on the right replaces the whole nested object |
| Set one nested value | `jsonb_set(features, '{area,living_m2}', '80')` | Creates only the last path step; if `area` is missing the document comes back unchanged, without an error |
| Set, creating the path | `features['area']['living_m2'] = '80'` (14+, in `UPDATE ... SET`) | Creates missing objects; a `NULL` column is treated as `{}` |
| Remove a key | `features - 'energy'` | `- text[]` removes several |
| Remove a nested key | `features #- '{area,balcony_m2}'` | |
| Append to an array | `jsonb_set(f, '{amenities}', coalesce(f -> 'amenities', '[]') \|\| '"lift"')` | `jsonb_set` is `STRICT`: a `NULL` new value makes the whole result `NULL` |
| Remove an array element by value | `jsonb_set(f, '{amenities}', (f -> 'amenities') - 'storage')` | `- text` on an array drops matching string elements |
| Insert into an array | `jsonb_insert(f, '{amenities,0}', '"fireplace"')` | No change if the array is missing |

```sql
-- Mark a listing renovated and record the new living area
UPDATE data.listings
SET features = jsonb_set(features || '{"renovated": 2025}', '{area,living_m2}', '84')
WHERE id = 1;

-- Same idea where the nested object may be missing: subscripts create it
UPDATE data.listings
SET features['area']['plot_m2'] = '1500'
WHERE id = 3;

-- Append an amenity, safe when the array does not exist yet
UPDATE data.listings
SET features = jsonb_set(features, '{amenities}',
                         coalesce(features -> 'amenities', '[]') || '"fiber"')
WHERE city = 'Voss';

-- Drop a key everywhere it is present (the WHERE avoids rewriting other rows)
UPDATE data.listings SET features = features - 'energy' WHERE features ? 'energy';
```

A recursive merge, for partial updates of nested settings:

```sql
CREATE FUNCTION private.jsonb_deep_merge(in_base jsonb, in_patch jsonb)
RETURNS jsonb
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
AS $$
    SELECT CASE
        WHEN jsonb_typeof(in_base) = 'object' AND jsonb_typeof(in_patch) = 'object' THEN
            (SELECT coalesce(jsonb_object_agg(k,
                        CASE WHEN p.v IS NULL THEN b.v
                             WHEN b.v IS NULL THEN p.v
                             ELSE private.jsonb_deep_merge(b.v, p.v) END), '{}')
             FROM jsonb_each(in_base) AS b(k, v)
             FULL JOIN jsonb_each(in_patch) AS p(k, v) USING (k))
        ELSE in_patch
    END;
$$;

SELECT private.jsonb_deep_merge('{"area": {"living_m2": 78, "balcony_m2": 6}}',
                                '{"area": {"living_m2": 80}, "lift": true}');
```

An `api` routine that applies a patch where JSON `null` means "remove":

```sql
CREATE FUNCTION api.patch_listing_features(in_listing_id bigint, in_patch jsonb)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
DECLARE
    l_result jsonb;
BEGIN
    IF jsonb_typeof(in_patch) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'patch must be a JSON object' USING ERRCODE = '22023';
    END IF;

    UPDATE data.listings
    SET features = (features || jsonb_strip_nulls(in_patch))
                   - ARRAY(SELECT key FROM jsonb_each(in_patch) WHERE value = 'null')
    WHERE id = in_listing_id
    RETURNING features INTO l_result;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'listing % not found', in_listing_id USING ERRCODE = 'U4001';
    END IF;
    RETURN l_result;
END;
$$;

REVOKE EXECUTE ON FUNCTION api.patch_listing_features(bigint, jsonb) FROM PUBLIC;

SELECT api.patch_listing_features(2, '{"garden_m2": 450, "rooms": null, "pool": false}');
```

A single `UPDATE` is atomic on its row, so no explicit `SELECT ... FOR UPDATE`
is needed for a read-modify-write expressed in one statement.

## Size and Write Cost

- Values over roughly 2 kB are compressed and moved out of line (TOAST). Any
  change, even one key, writes the whole value again, and every reader that
  needs one key decompresses the whole value.
- Keep growing data (histories, logs, comments) in child tables, not in an
  ever-longer array inside one document.
- Keep frequently updated counters and states in columns.
- 14+: `ALTER TABLE ... ALTER COLUMN features SET COMPRESSION lz4` uses lz4
  for newly written values (faster than the default `pglz`); 19 makes `lz4`
  the default (`default_toast_compression`). It needs a server built with lz4,
  as the PGDG packages and official images are.

```sql
SELECT pg_size_pretty(pg_relation_size('data.listings'))                       AS heap,
       pg_size_pretty(pg_relation_size(reltoastrelid))                          AS toast,
       (SELECT avg(pg_column_size(features))::int FROM data.listings)            AS avg_features_bytes
FROM pg_class
WHERE oid = 'data.listings'::regclass;
```

## Promoting a Key

When one key turns out to be hot, move it into the relational part:

1. **Expression index only:** `CREATE INDEX CONCURRENTLY` on the expression.
   No table rewrite; queries must use the exact expression.
2. **Stored generated column** (`GENERATED ALWAYS AS (features ->> 'agency')
   STORED`): a plain column for queries and tools, indexable. Adding it
   rewrites the table under an `ACCESS EXCLUSIVE` lock. 18+ virtual generated
   columns are added instantly but cannot be indexed.
3. **Real column with a foreign key:** add a nullable column, backfill in
   batches, add the FK `NOT VALID` and validate it, then stop writing the key
   into the document. See [schema-change-safety.md](schema-change-safety.md).

```sql
ALTER TABLE data.listings
    ADD COLUMN agency_code text REFERENCES data.agencies (code);

UPDATE data.listings
SET agency_code = features ->> 'agency',
    features    = features - 'agency'
WHERE features ? 'agency';

CREATE INDEX listings_agency_code_idx ON data.listings (agency_code);
```
