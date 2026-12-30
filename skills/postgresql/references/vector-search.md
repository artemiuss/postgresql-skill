# Vector Search with pgvector

pgvector adds vector types, distance operators and approximate nearest
neighbor (ANN) indexes to PostgreSQL. Embeddings then live next to the rows
they describe: one transaction updates both, and the same query can filter by
tenant, permissions or date and order by similarity.

Version notes: statements below are for pgvector 1.0 (supports PostgreSQL
15+); differences from 0.7/0.8 are marked. Check the installed version with
`SELECT extversion FROM pg_extension WHERE extname = 'vector';`.

Related: [full-text-search.md](full-text-search.md) (keyword search, used in
hybrid search), [partitioning.md](partitioning.md),
[performance-tuning.md](performance-tuning.md).

## When It Fits

- **Good fit**: up to tens of millions of vectors per index, data that must be
  filtered or joined with relational rows, teams that prefer one database to
  operate and back up.
- **Think twice**: hundreds of millions of vectors with tight latency targets,
  heavy write rates on very large HNSW graphs (index builds and vacuum get
  long), or when the index cannot stay in memory. A dedicated vector engine or
  sharding (Citus and similar) may serve those better.
- **Exact search needs no index.** For a few hundred thousand rows, or after a
  selective filter, a sequential or B-tree-driven scan computing every
  distance is exact and often fast enough.

## Decisions in Order

1. **Distance**: use what the embedding model was trained for, usually cosine.
   For vectors normalized to length 1, inner product gives the same order and is
   slightly cheaper.
2. **Type**: `vector` (4-byte floats). Use `halfvec` (2-byte) to halve storage
   and index size with little recall loss, and to index more than 2,000
   dimensions.
3. **Index**: HNSW unless build time or memory rules it out; IVFFlat for fast
   builds on static data. Build it after the bulk load.
4. **Filters**: decide early whether queries filter by a column (tenant,
   language, category): it shapes partial indexes or partitioning.
5. **Model changes**: embeddings from different models (or versions) are not
   comparable. Store which model produced each vector and re-embed into a new
   column or table when you switch.

## Types and Limits

| Type | Element | Column limit | HNSW / IVFFlat index limit | Literal |
|---|---|---|---|---|
| `vector(n)` | float4 | 16,000 dims | 2,000 dims | `'[0.1,0.2,0.3]'` |
| `halfvec(n)` (0.7+) | float2 | 16,000 dims | 4,000 dims | same as `vector` |
| `bit(n)` | 1 bit | PostgreSQL bit type | 64,000 dims | `'101'` |
| `sparsevec(n)` (0.7+) | float4, non-zero only | 16,000 non-zero | 1,000 non-zero (HNSW) | `'{1:0.5,7:0.2}/10'` |

| Distance | Operator | Function | Operator class (`vector_`, `halfvec_`, `sparsevec_` prefix) |
|---|---|---|---|
| Cosine | `<=>` | `cosine_distance()` | `*_cosine_ops` |
| Euclidean (L2) | `<->` | `l2_distance()` | `*_l2_ops` |
| Negative inner product | `<#>` | `inner_product()` (positive) | `*_ip_ops` |
| Manhattan (L1), 0.7+ | `<+>` | `l1_distance()` | `*_l1_ops` (HNSW only) |
| Hamming / Jaccard on `bit`, 0.7+ | `<~>` / `<%>` | `hamming_distance()` / `jaccard_distance()` | `bit_hamming_ops` / `bit_jaccard_ops` |

`<#>` returns the *negative* inner product so that ascending order means most
similar. Cosine similarity is `1 - (a <=> b)`.

## Schema

The example is a help center: pages are split into passages, and each passage
is embedded. The model is recorded per row so a model change can run side by
side.

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE data.help_pages (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_area  text        NOT NULL,
    locale        text        NOT NULL DEFAULT 'en',
    title         text        NOT NULL,
    updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE data.help_passages (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    page_id      bigint  NOT NULL REFERENCES data.help_pages (id) ON DELETE CASCADE,
    position     integer NOT NULL,              -- order within the page
    body         text    NOT NULL,
    model        text    NOT NULL,              -- e.g. 'text-embed-v3-768'
    embedding    vector(768) NOT NULL,
    UNIQUE (page_id, position)
);
CREATE INDEX help_passages_page_id_idx ON data.help_passages (page_id);
```

- **Chunking**: embed passages of a few hundred tokens, ideally along
  headings or paragraphs, with a small overlap. Whole long documents dilute the
  vector and exceed model input limits.
- **Re-embedding** when the source text changes: compare a hash of the passage
  text, or delete and reinsert the page's passages in one transaction.
- **Storage**: a `vector(768)` takes about 3 KB. pgvector's types use `EXTERNAL`
  storage, so large vectors move to TOAST uncompressed; `halfvec` halves the
  size. Keep the table narrow and the index in memory.

## Indexes

### HNSW

A layered proximity graph. Best speed/recall trade-off, can be built on an
empty table and stays accurate as rows are added; slower to build and larger
than IVFFlat.

```sql
CREATE INDEX help_passages_embedding_idx
    ON data.help_passages USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);   -- the defaults, written out
```

- `m` (default 16): links per node. Higher improves recall on hard data and
  grows the index.
- `ef_construction` (default 64): candidate list during the build. Higher builds
  a better graph, slower. Must be at least `2 * m`.
- Builds are fastest while the graph fits in `maintenance_work_mem` (pgvector
  emits a NOTICE when it no longer does) and use parallel workers
  (`max_parallel_maintenance_workers`, 0.6+).
- On a live table build with `CREATE INDEX CONCURRENTLY`. Vacuuming an HNSW
  index is slow on large tables; `REINDEX INDEX CONCURRENTLY` after mass
  deletes can be faster.

### IVFFlat

Clusters the vectors with k-means at build time and searches the nearest
clusters. Builds fast and small, but the clusters are trained on the rows
present at build time: build after loading, and rebuild when the data
distribution drifts.

```sql
-- An alternative to the HNSW index above: keep one ANN index per column and
-- operator, or the planner may pick the one with worse recall
CREATE INDEX help_passages_embedding_ivf_idx
    ON data.help_passages USING ivfflat (embedding vector_cosine_ops)
    WITH (lists = 100);
```

Choose `lists` around rows / 1000 up to a million rows and sqrt(rows) beyond.
Built on an (almost) empty table, it warns and gives poor recall.

### More than 2,000 dimensions, or less memory

Index a half-precision cast and query with the same expression:

```sql
CREATE TABLE data.image_embeddings (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    embedding  vector(3072) NOT NULL
);
CREATE INDEX image_embeddings_half_idx
    ON data.image_embeddings USING hnsw ((embedding::halfvec(3072)) halfvec_cosine_ops);

PREPARE similar_images(vector) AS
SELECT id
FROM data.image_embeddings
ORDER BY embedding::halfvec(3072) <=> $1::halfvec(3072)
LIMIT 10;
```

Binary quantization goes further: index `binary_quantize(embedding)::bit(n)`
with `bit_hamming_ops`, fetch a few times more candidates than needed by
Hamming distance, then re-rank them with the full vectors in an outer query.

## Queries

The index is used only for `ORDER BY <column> <operator> <constant or
parameter>` ascending, with a `LIMIT`, and only for the operator of the
index's operator class. `ORDER BY 1 - (embedding <=> $1) DESC` computes the same
order but cannot use the index.

```sql
PREPARE nearest_passages(vector) AS
SELECT p.id, p.page_id, p.body, 1 - (p.embedding <=> $1) AS similarity
FROM data.help_passages AS p
ORDER BY p.embedding <=> $1
LIMIT 8;
```

**Minimum similarity.** Do not put a distance condition next to the index
scan: with iterative scans (below) it can make HNSW keep walking the graph when
few rows qualify. Take the nearest rows in a `MATERIALIZED` CTE and filter
outside it:

```sql
PREPARE close_passages(vector, float8) AS
WITH candidates AS MATERIALIZED (
    SELECT id, page_id, embedding <=> $1 AS distance
    FROM data.help_passages
    ORDER BY embedding <=> $1
    LIMIT 40
)
SELECT id, page_id, 1 - distance AS similarity
FROM candidates
WHERE distance <= 1 - $2          -- $2: minimum cosine similarity, e.g. 0.75
ORDER BY distance;
```

**One result per page.** Collapse passages to their best hit per page after
the index has returned candidates; a window function over the whole table
would bypass the index:

```sql
PREPARE best_pages(vector) AS
WITH candidates AS MATERIALIZED (
    SELECT page_id, body, embedding <=> $1 AS distance
    FROM data.help_passages
    ORDER BY embedding <=> $1
    LIMIT 50
)
SELECT DISTINCT ON (c.page_id)
       c.page_id, hp.title, c.body AS best_passage, c.distance
FROM candidates AS c
JOIN data.help_pages AS hp ON hp.id = c.page_id
ORDER BY c.page_id, c.distance;
```

Order the final list by distance in the application or wrap the query once
more. For retrieval-augmented generation, pass the selected passages with
their page titles and IDs to the model so answers can cite sources.

## Filtering

ANN indexes find the nearest vectors first and apply other `WHERE` conditions
afterwards. With a selective filter, the first batch of candidates may contain
too few matching rows.

- **Iterative scans** keep fetching candidates until `LIMIT` rows pass the
  filter. pgvector 1.0 enables them for HNSW by default
  (`hnsw.iterative_scan = strict_order`, bounded by `hnsw.max_scan_tuples`,
  default 20,000). In 0.8 they exist but are off; before 0.8 an HNSW scan
  returns at most `hnsw.ef_search` (default 40) rows before filtering. IVFFlat
  needs `ivfflat.iterative_scan = relaxed_order` (0.8+).
- **Very selective filters** (one tenant among thousands): a B-tree index on the
  filter column with an exact distance computation over the remaining rows is
  both faster and exact.
- **Few distinct values** (a handful of locales): one partial HNSW index per
  value.
- **Many values that are always filtered on** (tenants): list or hash
  partitioning with an index per partition.

```sql
CREATE INDEX help_passages_embedding_v3_idx
    ON data.help_passages USING hnsw (embedding vector_cosine_ops)
    WHERE model = 'text-embed-v3-768';

PREPARE area_passages(vector, text) AS
SELECT p.id, p.body
FROM data.help_passages AS p
JOIN data.help_pages AS hp ON hp.id = p.page_id
WHERE hp.product_area = $2
  AND p.model = 'text-embed-v3-768'
ORDER BY p.embedding <=> $1
LIMIT 10;
```

## Hybrid Search with Keywords

Vectors find paraphrases; keywords find exact product names, error codes and
rare terms. Run both and merge the ranked lists with reciprocal rank fusion
(RRF): each list contributes `1 / (k + rank)`, `k` usually 60. RRF uses only
ranks, so `ts_rank` and cosine distance never have to be put on one scale.

```sql
ALTER TABLE data.help_passages
    ADD COLUMN body_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', body)) STORED;
CREATE INDEX help_passages_body_tsv_idx ON data.help_passages USING gin (body_tsv);

PREPARE hybrid_passages(vector, text) AS
WITH semantic AS (
    SELECT id, row_number() OVER (ORDER BY embedding <=> $1) AS rnk
    FROM (SELECT id, embedding FROM data.help_passages
          ORDER BY embedding <=> $1 LIMIT 40) AS s
), keyword AS (
    SELECT id, row_number() OVER (ORDER BY ts_rank_cd(body_tsv, q) DESC) AS rnk
    FROM data.help_passages, websearch_to_tsquery('english', $2) AS q
    WHERE body_tsv @@ q
    ORDER BY ts_rank_cd(body_tsv, q) DESC
    LIMIT 40
)
SELECT id,
       coalesce(1.0 / (60 + s.rnk), 0) + coalesce(1.0 / (60 + k.rnk), 0) AS rrf_score
FROM semantic AS s
FULL JOIN keyword AS k USING (id)
ORDER BY rrf_score DESC
LIMIT 10;
```

A cross-encoder re-ranker in the application, applied to the merged top 20-50,
improves precision further.

## Query-Time Tuning and Recall

| Setting | Default | Effect |
|---|---|---|
| `hnsw.ef_search` | 40 | Candidate list per HNSW search; higher = better recall, slower. Must be at least `LIMIT` without iterative scans |
| `ivfflat.probes` | `sqrt(lists)` in 1.0 (setting `-1`); 1 before | Clusters searched; `probes = lists` is exact and the planner then skips the index |
| `hnsw.iterative_scan` | `strict_order` in 1.0, `off` in 0.8 | `relaxed_order` is faster but may return results slightly out of order |

Set them per transaction with `SET LOCAL` so pooled connections do not keep
them. Measure recall against exact search on a sample of real queries:

```sql
BEGIN;
SET LOCAL hnsw.ef_search = 100;
CREATE TEMP TABLE approx_hits ON COMMIT DROP AS
SELECT id FROM data.help_passages
ORDER BY embedding <=> (SELECT embedding FROM data.help_passages ORDER BY id LIMIT 1)
LIMIT 10;

SET LOCAL enable_indexscan = off;          -- force exact search
SELECT count(*) * 10 AS recall_pct         -- share of exact top 10 found by the index
FROM (SELECT id FROM data.help_passages
      ORDER BY embedding <=> (SELECT embedding FROM data.help_passages ORDER BY id LIMIT 1)
      LIMIT 10) AS exact
JOIN approx_hits USING (id);
COMMIT;
```

Confirm the plan uses the index (`Index Scan using ..._idx`) with `EXPLAIN`;
a sort over a sequential scan means the `ORDER BY` does not match the index
expression, operator or type.

## Loading and Operations

- **Bulk load with `COPY`** (vectors as text `[0.1,0.2,...]`, or binary COPY
  through pgvector's client libraries), then build the index. Inserting into an
  existing HNSW index row by row is much slower than building it once.
- Raise `maintenance_work_mem` for the session that builds the index (e.g.
  `SET maintenance_work_mem = '8GB'`, within the server's RAM) and keep
  `max_parallel_maintenance_workers` above 0.
- **Normalize** vectors once at write time (`l2_normalize()`, 0.7+) if you use
  inner product.
- **Backups and replicas** carry the index like any other; a restore rebuilds
  it, which takes the same time as the original build.

## Functions Called Through an API Schema

pgvector's types and operators live in the schema the extension was created in
(`public` by default). A `SECURITY DEFINER` function with
`SET search_path = data, pg_temp` fails with `operator does not exist: vector
<=> vector`. List the extension schema before `pg_temp`, and make sure
untrusted roles cannot create objects in it (databases created by 15+ revoke
`CREATE` on `public` from `PUBLIC`; older or upgraded ones may not):

```sql
CREATE FUNCTION api.search_help(in_query vector(768), in_limit integer DEFAULT 8)
RETURNS TABLE (passage_id bigint, page_id bigint, similarity float8)
LANGUAGE sql STABLE
SECURITY DEFINER
SET search_path = data, public, pg_temp
AS $$
    SELECT id, page_id, 1 - (embedding <=> in_query)
    FROM data.help_passages
    ORDER BY embedding <=> in_query
    LIMIT in_limit;
$$;

REVOKE EXECUTE ON FUNCTION api.search_help(vector, integer) FROM PUBLIC;

SELECT * FROM api.search_help((SELECT embedding FROM data.help_passages ORDER BY id LIMIT 1), 3);
```

Alternatively install extensions into a dedicated schema (`CREATE EXTENSION
vector SCHEMA extensions`) and list that schema instead.
