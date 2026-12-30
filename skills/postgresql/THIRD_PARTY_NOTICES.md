# Third-Party Notices

## PlanetScale database-skills (MIT)

These files in `references/` were imported from
https://github.com/planetscale/database-skills/tree/main/skills/postgres/references
and have been modified since (factual corrections and version notes):

- `process-architecture.md`
- `memory-management-ops.md`
- `mvcc-transactions.md`
- `wal-operations.md`
- `storage-layout.md`

They are used under the following license:

```text
MIT License

Copyright (c) 2026 PlanetScale

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Trivadis PL/SQL & SQL Coding Guidelines

`references/coding-standards-trivadis.md` adapts the rules of the Trivadis PL/SQL & SQL
Coding Guidelines, version 4.4 (Apache License 2.0; archived at
https://github.com/PhilippSalvisberg/plsql-and-sql-coding-guidelines and
published at https://philippsalvisberg.github.io/plsql-and-sql-coding-guidelines/v4.4/),
to PostgreSQL PL/pgSQL: the naming prefixes, the formatting rules and the
language-usage rules, referenced by their rule numbers (G-xxxx). The rules are
restated in our own words with PostgreSQL-specific reasoning and new examples;
no text or code from the guidelines is copied. License text:
https://www.apache.org/licenses/LICENSE-2.0. The name "Trivadis" only
identifies the source of the rules.

## Acknowledgement

The topic structure of an earlier version of this skill was inspired by
https://github.com/wimolivier/postgresql-best-practices. The reference files
that came from that project have since been rewritten from scratch, with new
text, outlines and examples.
