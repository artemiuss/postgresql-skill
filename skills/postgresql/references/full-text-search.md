# Full-Text Search

PostgreSQL's built-in full-text search (FTS) turns text into normalized
lexemes, indexes them with GIN and matches them against a query language with
AND, OR, NOT, prefixes and phrases. Together with `pg_trgm` for typos and
substrings it covers search boxes, filters on descriptions and document
search inside one transactional database.

Related: [indexes-constraints.md](indexes-constraints.md) (GIN, partial and
expression indexes), [performance-tuning.md](performance-tuning.md) (reading
plans), [vector-search.md](vector-search.md) (semantic search),
[jsonb-patterns.md](jsonb-patterns.md).

## Choosing a Tool

| Requirement | Use |
|---|---|
| Words in any order, stemming (`cooking` finds `cooked`), ranking | FTS: `tsvector` + GIN |
| Substring anywhere (`%vind%`), typo tolerance, similar names | `pg_trgm` GIN index with `LIKE`/`ILIKE`/`%` |
| Prefix of a whole value (`starts with`) | B-tree with `text_pattern_ops` (or the `C` collation) and `LIKE 'abc%'` |
| Meaning rather than words ("cheap" finds "inexpensive") | Embeddings: [vector-search.md](vector-search.md), possibly mixed with FTS |
| Language-aware relevance tuning, many languages per document, analytics over billions of documents | An external engine (OpenSearch, Elasticsearch, Typesense ...) fed from PostgreSQL |

Rules that save the most trouble:

- **Always name the configuration** (`to_tsvector('english', ...)`). The
  one-argument form depends on `default_text_search_config`, so it is not
  immutable: it cannot be used in an index or a generated column, and query and
  index can silently disagree.
- **Store the vector in a generated column** and index it with GIN. Combine
  columns with `setweight()` and `coalesce()`; a NULL part makes the whole
  vector NULL.
- **Parse user input with `websearch_to_tsquery()`**. It never raises a syntax
  error. `to_tsquery()` raises one on plain input such as `tomato sauce`.
- **Rank and highlight only the page you return.** Both read every candidate
  document; the index only finds candidates.

## From Text to Lexemes

A configuration chains a parser (splits text into tokens such as words,
numbers, e-mail addresses) with dictionaries per token type (stop words,
stemming). The result is a `tsvector`: sorted lexemes with their positions.

```sql
SELECT to_tsvector('english', 'Slow-cooked beef ragu, cooking for two hours');
-- 'beef':4 'cook':3,6 'hour':9 'ragu':5 'slow':2 'slow-cook':1 'two':8
-- ('for' is a stop word: dropped, but it still occupies position 7)

SELECT to_tsvector('simple', 'Slow-cooked beef ragu');   -- no stemming, no stop words
-- 'beef':4 'cooked':3 'ragu':5 'slow':2 'slow-cooked':1

SELECT to_tsvector('english', 'slow-cooked beef') @@ to_tsquery('english', 'cooking');   -- true: both stem to 'cook'
```

Configurations installed: `\dF` in psql, or `SELECT cfgname FROM pg_ts_config;`
(`simple` plus about 30 languages, more in newer releases). Use `simple` for
names, codes and identifiers that must not be stemmed.

The query side is a `tsquery`:

| Operator | Meaning | Example |
|---|---|---|
| `&` | both | `'beef & ragu'` |
| `\|` | either; binds more loosely than `&` | `'beef \| lamb'` |
| `!` | not | `'ragu & !beef'` |
| `<->` | next word | `'slow <-> cook'` |
| `<N>` | exactly N positions later (`<1>` = `<->`) | `'beef <2> ragu'` matches "beef with ragu", not "beef ragu" |
| `:*` | prefix | `'parm:*'` matches `parmesan`, `parma` |
| `:A`, `:AB` | only lexemes with these weights | `'ragu:A'` (title only) |

There is no "within N words" operator: `<N>` is an exact distance.

## Storing and Indexing

```sql
CREATE TABLE data.recipes (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title         text        NOT NULL,
    summary       text,
    instructions  text        NOT NULL,
    cuisine       text        NOT NULL,
    author_id     bigint      NOT NULL,
    is_published  boolean     NOT NULL DEFAULT false,
    published_at  timestamptz,
    favorites     integer     NOT NULL DEFAULT 0,
    search_doc    tsvector GENERATED ALWAYS AS (
                      setweight(to_tsvector('english', title), 'A') ||
                      setweight(to_tsvector('english', coalesce(summary, '')), 'B') ||
                      setweight(to_tsvector('english', instructions), 'D')
                  ) STORED
);

CREATE INDEX recipes_search_doc_idx ON data.recipes USING gin (search_doc);
```

Notes on the index choice:

- **GIN** is the default for text search: exact, fast to query, slower to
  update. Fresh entries go to a pending list (`fastupdate`, size
  `gin_pending_list_limit`, default 4MB) that is merged by vacuum, autoanalyze or
  when it fills up; a
  large pending list slows searches.
- **GiST** on `tsvector` is lossy (every hit is rechecked against the row) and
  slower to search. Consider it only for small, write-heavy tables or when the
  index must also serve other GiST operators.
- **Expression index instead of a column** (`USING gin (to_tsvector('english',
  body))`) saves the storage but every query must repeat the expression
  exactly, and ranking recomputes the vector from the text.
- **A trigger-maintained column** is only needed when the vector depends on
  other tables (tags, author names): a generated column can read only its own
  row.

Filtering by another column as well: a plain B-tree on that column usually
combines with the GIN index through a BitmapAnd. To put both in one GIN index,
or to restrict the index to the rows that are searched:

```sql
CREATE EXTENSION IF NOT EXISTS btree_gin;   -- GIN operator classes for scalar types

CREATE INDEX recipes_cuisine_search_idx
    ON data.recipes USING gin (cuisine, search_doc);

CREATE INDEX recipes_published_search_idx
    ON data.recipes USING gin (search_doc)
    WHERE is_published;
```

A query uses the partial index only when its `WHERE` implies
`is_published`.

## Parsing User Input

| Function | Input | On bad input |
|---|---|---|
| `websearch_to_tsquery` | Search-box syntax: `"phrase"`, `-word`, `or` | Never fails; may return an empty query |
| `plainto_tsquery` | Plain words, all required | Never fails |
| `phraseto_tsquery` | Words that must appear in this order | Never fails |
| `to_tsquery` | Full tsquery syntax, for queries your code builds | Raises `syntax error in tsquery` |

```sql
SELECT websearch_to_tsquery('english', 'pasta "tomato sauce" -cream or pesto');
-- 'pasta' & 'tomato' <-> 'sauc' & !'cream' | 'pesto'
-- & binds tighter: (pasta AND "tomato sauce" AND NOT cream) OR pesto

SELECT phraseto_tsquery('english', 'slow cooked beef');
-- 'slow' <-> 'cook' <-> 'beef'
```

Input made only of stop words (`the`, `and`) gives an empty query with a
NOTICE; it matches nothing. Check `numnode(query) = 0` and show "no results"
or fall back to trigram matching.

Prefix search for "search as you type": `websearch_to_tsquery` has no prefix
syntax, so build the query from sanitized words. Keep only word characters,
or the user's `&`, `|` and `:` become operators:

```sql
SELECT string_agg(quote_literal(w) || ':*', ' & ')::tsquery AS typed_so_far
FROM regexp_split_to_table(lower('Parm  chick'), '\W+') AS w
WHERE w <> '';
-- 'parm':* & 'chick':*   (cast to tsquery: no stemming of the fragments;
-- NULL when nothing is left of the input)
```

## Searching and Ranking

```sql
SELECT r.id, r.title,
       ts_rank(r.search_doc, q) AS rank
FROM data.recipes AS r,
     websearch_to_tsquery('english', 'mushroom risotto') AS q
WHERE r.search_doc @@ q
  AND r.is_published
ORDER BY rank DESC, r.id
LIMIT 20;
```

- `ts_rank` scores by how often the terms occur; `ts_rank_cd` (cover
  density) also rewards terms that occur close together and returns 0 for a
  vector without positions (`strip()`).
- **Weights**: the optional first argument is `{D, C, B, A}`, default
  `{0.1, 0.2, 0.4, 1.0}`. `ts_rank('{0.05, 0.1, 0.5, 1.0}', search_doc, q)`
  makes summary hits (B) count for more.
- **Normalization** (last argument, a bit mask) offsets the advantage of long
  documents: `1` divides by 1 + log(length), `2` by length, `32` maps the rank
  into 0..1 (rank / (rank + 1)). Combine with `|`.
- **Mixing in other signals** works on the ranked page or a capped candidate
  set: multiply by a popularity factor such as `ln(2 + favorites)` or a decay
  on age.

```sql
SELECT id, title,
       ts_rank_cd(search_doc, q, 1)
         * ln(2 + favorites)
         / (1 + extract(epoch FROM now() - published_at) / 86400 / 365) AS score
FROM data.recipes,
     websearch_to_tsquery('english', 'risotto') AS q
WHERE search_doc @@ q
  AND is_published
ORDER BY score DESC
LIMIT 20;
```

Ranking cost grows with the number of matches, not with `LIMIT`: a common word
that matches half the table ranks half the table. A rank threshold in `WHERE`
does not help, it is computed for every match too. Narrow the candidates with
indexable conditions (cuisine, date range, tenant) or require more words.

**Pagination**: `OFFSET` reranks everything skipped. Keyset pagination on
`(rank, id)` works because the rank of a row is stable for the same query:

```sql
PREPARE recipe_page(text, real, bigint) AS
SELECT id, title, ts_rank(search_doc, q) AS rank
FROM data.recipes, websearch_to_tsquery('english', $1) AS q
WHERE search_doc @@ q
  AND (ts_rank(search_doc, q), id) < ($2, $3)   -- last rank and id of the previous page
ORDER BY rank DESC, id DESC
LIMIT 20;

EXECUTE recipe_page('mushroom risotto', 1e9, 9223372036854775807);   -- first page
```

## Snippets with ts_headline

`ts_headline` works on the original text, not on the vector, so it reparses
every document it is given. Call it only for the rows of the current page:

```sql
SELECT p.id, p.title,
       ts_headline('english', p.instructions, p.q,
                   'StartSel=<mark>, StopSel=</mark>, MaxFragments=2, MaxWords=18, MinWords=6')
FROM (
    SELECT id, title, instructions, q
    FROM data.recipes, websearch_to_tsquery('english', 'saffron') AS q
    WHERE search_doc @@ q
    ORDER BY ts_rank(search_doc, q) DESC
    LIMIT 10
) AS p;
```

Options: `MaxFragments` (0, the default, returns one headline instead of
fragments), `MaxWords`/`MinWords` (fragment length), `ShortWord` (shorter words
are trimmed at fragment edges), `FragmentDelimiter` (default ` ... `),
`HighlightAll` (use the whole text and ignore the length options). The output
is not HTML-escaped: escape the text first if it is shown in a page.

## Several Languages

A configuration stems for one language. For mixed-language rows, store the
language as a code and map it to a configuration in an `IMMUTABLE` function,
which a generated column may call. (Avoid a `regconfig` column:
`pg_upgrade` refuses tables with `regconfig` columns.)

```sql
CREATE FUNCTION private.ts_config_for(in_lang text)
RETURNS regconfig
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT CASE in_lang
               WHEN 'en' THEN 'pg_catalog.english'
               WHEN 'de' THEN 'pg_catalog.german'
               WHEN 'fr' THEN 'pg_catalog.french'
               WHEN 'es' THEN 'pg_catalog.spanish'
               ELSE 'pg_catalog.simple'
           END::regconfig;
$$;

CREATE TABLE data.recipe_reviews (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    recipe_id  bigint NOT NULL REFERENCES data.recipes (id),
    lang       text   NOT NULL DEFAULT 'en' CHECK (lang ~ '^[a-z]{2}$'),
    body       text   NOT NULL,
    search_doc tsvector GENERATED ALWAYS AS
                   (to_tsvector(private.ts_config_for(lang), body)) STORED
);
CREATE INDEX recipe_reviews_search_doc_idx ON data.recipe_reviews USING gin (search_doc);

INSERT INTO data.recipes (title, instructions, cuisine, author_id)
VALUES ('Kartoffelsalat', 'Boil the potatoes, slice, dress while warm.', 'german', 1);
INSERT INTO data.recipe_reviews (recipe_id, lang, body)
VALUES (currval(pg_get_serial_sequence('data.recipes', 'id')), 'de',
        'Die Kartoffel bleibt fest, sehr gut mit Gurken.');

-- Query with the reader's language, restricted to reviews in that language
SELECT id, body
FROM data.recipe_reviews
WHERE lang = 'de'
  AND search_doc @@ websearch_to_tsquery(private.ts_config_for('de'), 'Kartoffeln');
```

If the mapping function changes, the stored vectors do not: rewrite the rows
(`UPDATE ... SET lang = lang`) and the index. Searching across languages
without knowing the reader's language works only roughly: OR the queries for
several configurations, or use `simple` for both sides.

**Accents**: the `unaccent` extension provides a dictionary that strips
diacritics. Put it in front of the stemmer in a copied configuration:

```sql
CREATE EXTENSION IF NOT EXISTS unaccent;

CREATE TEXT SEARCH CONFIGURATION public.spanish_noaccent (COPY = pg_catalog.spanish);
ALTER TEXT SEARCH CONFIGURATION public.spanish_noaccent
    ALTER MAPPING FOR hword, hword_part, word WITH unaccent, spanish_stem;

SELECT to_tsvector('public.spanish_noaccent', 'Paella con azafrán')
       @@ to_tsquery('public.spanish_noaccent', 'azafran');   -- true
```

## Synonyms and Custom Dictionaries

Synonym, thesaurus and Ispell dictionaries read files from
`$SHAREDIR/tsearch_data/` on the database server (`pg_config --sharedir`), so
they are unavailable on most managed services and must be deployed to every
replica. A synonym file maps one word per line (`aubergine eggplant`); then:

```sql
CREATE TEXT SEARCH DICTIONARY public.kitchen_synonyms (
    TEMPLATE = synonym,
    SYNONYMS = kitchen_synonyms      -- reads kitchen_synonyms.syn
);
ALTER TEXT SEARCH CONFIGURATION public.spanish_noaccent
    ALTER MAPPING FOR asciiword WITH public.kitchen_synonyms, spanish_stem;
```

Where server files are not an option, expand synonyms in the application or in
a lookup table before building the query (`'aubergine | eggplant'`).

## Typos, Substrings and Autocomplete: pg_trgm

Trigram indexes compare strings by shared three-character sequences. They are
independent of language and catch typos that stemming cannot.

```sql
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX recipes_title_trgm_idx ON data.recipes USING gin (title gin_trgm_ops);

-- Substring and case-insensitive match, served by the trigram index
SELECT id, title FROM data.recipes WHERE title ILIKE '%risott%';

-- Typo tolerance: % is indexable, a similarity() comparison in WHERE is not
SELECT id, title, similarity(title, 'risoto milanese') AS sim
FROM data.recipes
WHERE title % 'risoto milanese'
ORDER BY sim DESC
LIMIT 10;
```

- `%` uses `pg_trgm.similarity_threshold` (default 0.3); raise it per
  session or transaction (`SET LOCAL`) for stricter matching. `<%` and
  `word_similarity()` match the search string against any part of a longer
  value, which suits short queries against long titles.
- With a GiST trigram index (`gist_trgm_ops`) the distance operator `<->`
  supports `ORDER BY title <-> 'query' LIMIT n` as an index-ordered scan.
- Patterns with fewer than three characters cannot use the index usefully.

A common combination: run the FTS query first, and fall back to (or append)
trigram matches on the title when it returns few rows. For autocomplete,
trigram or prefix matching against a small table of distinct titles or past
search terms is cheaper than searching the full documents on each keystroke.

## Facet Counts

Counts per category for the current search come from the same matching set;
compute them once with `GROUPING SETS` instead of one query per facet:

```sql
SELECT cuisine, is_published, count(*) AS hits
FROM data.recipes
WHERE search_doc @@ websearch_to_tsquery('english', 'risotto')
GROUP BY GROUPING SETS ((cuisine), (is_published), ())
ORDER BY cuisine NULLS LAST, is_published NULLS LAST;
```

For very common terms these counts are as expensive as ranking; cap them
(count up to 1000, display "1000+") or cache them.

## Limits and Pitfalls

- A `tsvector` must be smaller than 1 MB; positions above 16383 are clamped to
  16383 and at most 256 positions are kept per lexeme. For long documents,
  index a summary or split the text into sections.
- `to_tsvector` on a `jsonb` value indexes only its string values (and with
  `jsonb_to_tsvector` you choose which kinds: strings, numbers, keys).
- Stop words are dropped from documents too, so a phrase query
  `'to <-> be'` cannot match: both words are stop words in `english`.
- Changing a configuration (new dictionary, new mapping) does not touch stored
  vectors. Recompute them and rebuild the index.
- Check that the index is used: `EXPLAIN (ANALYZE, BUFFERS)` should show a
  Bitmap Index Scan on the GIN index. A Seq Scan usually means the query
  expression or configuration differs from the indexed one, or that the term
  is so common that scanning is cheaper.

```sql
EXPLAIN (COSTS OFF)
SELECT id FROM data.recipes
WHERE search_doc @@ websearch_to_tsquery('english', 'saffron');
```
