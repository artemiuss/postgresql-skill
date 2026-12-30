#!/usr/bin/env python3
"""Run the ```sql examples in this skill's Markdown files against PostgreSQL.

Every Markdown file gets a fresh database. Its sql blocks run in document
order, one psql session per block, so later examples can use objects that
earlier examples created. A block passes when psql reports no ERROR.

Blocks that cannot run as written (templates, fragments, Oracle source,
version-specific syntax, examples that need files or other servers) are
listed in tests/expectations/<file-stem>.txt, keyed by a hash of the block
text. Editing a block changes its hash, so its expectation must be updated
too; --strict reports expectations whose block no longer exists.

Expectation file syntax (one entry per line, '#' starts a comment):

    <hash> <directive> [<directive> ...] -- <reason>
    *      <directive> [<directive> ...] -- <reason>    (whole file)

Directives:
    skip               never run the block
    pg>=N, pg<N        run only on these server major versions
    needs=ext[,ext]    run only if the extensions are available on the server
    error[=STATE,...]  the block must fail. With SQLSTATEs given, every error in
                       the block must have one of them (25P02 is accepted after an
                       earlier error, for the rest of an aborted transaction), so
                       an expected error cannot hide an unrelated later failure
    isolate            run inside BEGIN ... ROLLBACK with a scratch schema first in
                       search_path: unqualified objects it creates neither clash
                       with earlier blocks nor survive it (for "bad" examples)
    fresh              run in a new empty database (no fixture, no earlier blocks):
                       for complete scripts that recreate objects defined earlier
    alone              run in a new database with only the fixture (no earlier
                       blocks): for alternative definitions of earlier objects
    prepare            run a single statement that uses $1, $2 ... placeholders as
                       PREPARE ... AS <statement>: names and types are checked,
                       nothing is executed
    crondb             run in the cron.database_name database, where pg_cron is
                       installed (skipped when pg_cron is not loaded); jobs the
                       block schedules are removed afterwards

tests/fixtures/<file-stem>.sql, when present, runs before the file's blocks.

WARNINGs from blocks (for example SET LOCAL outside a transaction block) are
reported, but do not fail a block. --plpgsql-check runs the plpgsql_check
extension, when the server has it, on the PL/pgSQL functions each file
created and reports what it finds; it never fails the run either.

Connection: --container NAME runs psql inside a Docker container through
`docker exec`; otherwise the local psql is used with the usual libpq
environment variables (PGHOST, PGPORT, PGUSER, PGPASSWORD).
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXPECTATIONS_DIR = ROOT / "tests" / "expectations"
FIXTURES_DIR = ROOT / "tests" / "fixtures"
SKILL_DIR = ROOT / "skills" / "postgresql"

PGOPTIONS = " ".join([
    "-c statement_timeout=30s",
    "-c lock_timeout=5s",
    "-c idle_in_transaction_session_timeout=60s",
    "-c client_min_messages=warning",
])
PSQL_FLAGS = [
    "-X", "-q",
    "-v", "ON_ERROR_STOP=0",
    "-v", "VERBOSITY=verbose",
    "-v", "SHOW_CONTEXT=never",
    "-P", "pager=off",
]
# One line, so error line numbers shift by exactly one. Unqualified objects the
# block creates land in a scratch schema that the final ROLLBACK removes.
ISOLATE_BEGIN = ("BEGIN; CREATE SCHEMA example_scratch; SELECT set_config('search_path', "
                 "'example_scratch, ' || current_setting('search_path'), true);\n")
FENCE_RE = re.compile(r"^(?P<indent>\s*)(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
# psql:<stdin>:12: ERROR:  42P01: relation "x" does not exist
DIAG_RE = re.compile(
    r"^psql:[^:]*:(?P<line>\d+): (?P<level>[A-Z]+):\s+(?:(?P<state>[0-9A-Z]{5}): )?(?P<msg>.*)$")
# psql:<stdin>:12: error: \copy: ...   (client-side errors)
CLIENT_ERR_RE = re.compile(r"^psql:[^:]*:(?P<line>\d+): (?:error: )?(?P<msg>.*)$")
NON_ERROR_LEVELS = {"WARNING", "NOTICE", "INFO", "DEBUG", "LOG", "DETAIL", "HINT",
                    "LOCATION", "CONTEXT", "QUERY", "STATEMENT"}


class Block:
    def __init__(self, doc, index, line, text):
        self.doc = doc
        self.index = index
        self.line = line          # 1-based line of the first content line
        self.text = text
        self.hash = block_hash(text)

    def first_line(self):
        for raw in self.text.splitlines():
            s = raw.strip()
            if s and not s.startswith("--"):
                return s[:90]
        return self.text.strip().splitlines()[0][:90] if self.text.strip() else ""


def block_hash(text):
    lines = [l.rstrip() for l in text.strip("\n").splitlines()]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()[:8]


def extract_blocks(path):
    """Yield the ```sql blocks of a Markdown file (CommonMark fence rules)."""
    blocks = []
    lines = path.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        m = FENCE_RE.match(lines[i])
        if not m:
            i += 1
            continue
        fence, info = m.group("fence"), m.group("info").strip()
        if fence[0] == "`" and "`" in info:
            i += 1
            continue
        indent = len(m.group("indent"))
        lang = info.split()[0].lower() if info else ""
        body, j = [], i + 1
        while j < len(lines):
            c = re.match(r"^\s*(`{3,}|~{3,})\s*$", lines[j])
            if c and c.group(1)[0] == fence[0] and len(c.group(1)) >= len(fence):
                break
            raw = lines[j]
            body.append(raw[indent:] if raw[:indent].strip() == "" else raw.lstrip())
            j += 1
        if lang in ("sql", "postgresql", "postgres", "psql", "plpgsql", "pgsql"):
            blocks.append(Block(path.name, len(blocks) + 1, i + 2, "\n".join(body) + "\n"))
        i = j + 1
    return blocks


class Expectation:
    def __init__(self, key, directives, reason, lineno):
        self.key = key
        self.reason = reason
        self.lineno = lineno
        self.skip = False
        self.isolate = False
        self.prepare = False
        self.fresh = False
        self.alone = False
        self.crondb = False
        self.error = None         # None, () for any error, or a tuple of SQLSTATEs
        self.min_pg = None
        self.max_pg = None        # exclusive
        self.needs = []
        for d in directives:
            if d == "skip":
                self.skip = True
            elif d == "isolate":
                self.isolate = True
            elif d == "prepare":
                self.prepare = True
            elif d == "fresh":
                self.fresh = True
            elif d == "alone":
                self.alone = True
            elif d == "crondb":
                self.crondb = True
            elif d == "error":
                self.error = ()
            elif d.startswith("error="):
                self.error = tuple(e for e in d.split("=", 1)[1].upper().split(",") if e)
            elif d.startswith("pg>="):
                self.min_pg = int(d[4:])
            elif d.startswith("pg<"):
                self.max_pg = int(d[3:])
            elif d.startswith("needs="):
                self.needs += [e for e in d[6:].split(",") if e]
            else:
                raise ValueError("unknown directive %r" % d)

    def merge(self, other):
        self.skip = self.skip or other.skip
        self.isolate = self.isolate or other.isolate
        self.prepare = self.prepare or other.prepare
        self.fresh = self.fresh or other.fresh
        self.alone = self.alone or other.alone
        self.crondb = self.crondb or other.crondb
        if other.error is not None:
            self.error = other.error
        if other.min_pg is not None:
            self.min_pg = max(self.min_pg or 0, other.min_pg)
        if other.max_pg is not None:
            self.max_pg = min(self.max_pg or 10**6, other.max_pg)
        self.needs += other.needs
        self.reason = "; ".join(r for r in (self.reason, other.reason) if r)


def load_expectations(doc):
    path = EXPECTATIONS_DIR / (Path(doc).stem + ".txt")
    entries = {}
    if not path.exists():
        return entries, path
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0] if raw.lstrip().startswith("#") else raw
        if not line.strip():
            continue
        spec, _, reason = line.partition(" -- ")
        parts = spec.split()
        if len(parts) < 2:
            raise ValueError("%s:%d: expected '<hash> <directive> -- <reason>'" % (path, n))
        exp = Expectation(parts[0], parts[1:], reason.strip(), n)
        if not exp.reason:
            raise ValueError("%s:%d: a reason after ' -- ' is required" % (path, n))
        if parts[0] in entries:
            entries[parts[0]].merge(exp)
        else:
            entries[parts[0]] = exp
    return entries, path


class Server:
    def __init__(self, args):
        self.args = args
        env = dict(os.environ)
        env["PGOPTIONS"] = PGOPTIONS
        self.env = env

    def psql_cmd(self, db, extra=()):
        if self.args.container:
            base = ["docker", "exec", "-i", "-e", "PGOPTIONS=" + PGOPTIONS,
                    self.args.container, "psql", "-U", self.args.user]
        else:
            base = shlex.split(self.args.psql) + ["-U", self.args.user]
        return base + PSQL_FLAGS + list(extra) + ["-d", db, "-f", "-"]

    def run(self, db, sql, timeout=None, extra=()):
        timeout = timeout or self.args.timeout
        try:
            p = subprocess.run(self.psql_cmd(db, extra), input=sql, capture_output=True,
                               text=True, timeout=timeout, env=self.env)
            return p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            err = e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")
            return -1, out, err + "\nTIMEOUT after %ss" % timeout

    def query(self, sql, db="postgres"):
        rc, out, err = self.run(db, sql, extra=("-A", "-t", "-v", "ON_ERROR_STOP=1"))
        if rc != 0:
            raise RuntimeError("admin query failed (%s): %s\n%s" % (rc, sql, err.strip()))
        return [l for l in out.splitlines() if l.strip()]


def parse_errors(stderr, line_offset=0):
    errors = []
    for raw in stderr.splitlines():
        m = DIAG_RE.match(raw)
        if m:
            if m.group("level") in NON_ERROR_LEVELS:
                continue
            errors.append({"line": int(m.group("line")) - line_offset,
                           "sqlstate": m.group("state") or "?????",
                           "message": m.group("msg").strip()})
            continue
        m = CLIENT_ERR_RE.match(raw)
        if m:
            errors.append({"line": int(m.group("line")) - line_offset,
                           "sqlstate": "CLIENT", "message": m.group("msg").strip()})
        elif raw.startswith("TIMEOUT after") or raw.startswith("psql: error:"):
            errors.append({"line": 0, "sqlstate": "HARNESS", "message": raw.strip()})
    return errors


def parse_warnings(stderr, line_offset=0):
    warnings = []
    for raw in stderr.splitlines():
        m = DIAG_RE.match(raw)
        if m and m.group("level") == "WARNING":
            warnings.append({"line": int(m.group("line")) - line_offset,
                             "sqlstate": m.group("state") or "?????",
                             "message": m.group("msg").strip()})
    return warnings


def unexpected_errors(errors, expected):
    """Errors of a block expected to fail with one of the SQLSTATEs in expected."""
    if not expected:
        return []
    bad = []
    for n, e in enumerate(errors):
        if e["sqlstate"] in expected:
            continue
        if e["sqlstate"] == "25P02" and n > 0:
            continue    # the rest of a transaction that an expected error aborted
        bad.append(e)
    return bad


def db_name(doc):
    return "ex_" + re.sub(r"[^a-z0-9]+", "_", Path(doc).stem.lower())


def snapshot(server):
    return {
        "roles": set(server.query("SELECT rolname FROM pg_roles")),
        "slots": set(server.query("SELECT slot_name FROM pg_replication_slots")),
        "spaces": set(server.query("SELECT spcname FROM pg_tablespace")),
        "dbs": set(server.query("SELECT datname FROM pg_database")),
    }


def cleanup(server, db, before):
    """Drop what a file's examples created outside its own database."""
    q = server.query
    for slot in set(q("SELECT slot_name FROM pg_replication_slots")) - before["slots"]:
        q("SELECT pg_drop_replication_slot('%s')" % slot.replace("'", "''"))
    server.run("postgres", "DROP DATABASE IF EXISTS %s WITH (FORCE);" % db)
    # Databases and roles named scratch_* are left alone for manual experiments.
    for other in set(q("SELECT datname FROM pg_database WHERE datname NOT LIKE 'scratch\\_%'"))\
            - before["dbs"] - {db}:
        server.run("postgres", 'DROP DATABASE IF EXISTS "%s" WITH (FORCE);' % other.replace('"', '""'))
    for spc in set(q("SELECT spcname FROM pg_tablespace")) - before["spaces"]:
        server.run("postgres", 'DROP TABLESPACE IF EXISTS "%s";' % spc.replace('"', '""'))
    for role in set(q("SELECT rolname FROM pg_roles WHERE rolname NOT LIKE 'scratch\\_%'")) - before["roles"]:
        r = '"%s"' % role.replace('"', '""')
        server.run("postgres", "DROP OWNED BY %s; DROP ROLE IF EXISTS %s;" % (r, r))
    server.run("postgres", "ALTER SYSTEM RESET ALL;\nSELECT pg_reload_conf();")


def run_file(server, path, info, args):
    doc = path.name
    blocks = extract_blocks(path)
    expectations, exp_path = load_expectations(doc)
    results = []
    stale = [k for k in expectations if k != "*" and k not in {b.hash for b in blocks}]
    file_exp = expectations.get("*")
    if not blocks:
        return results, stale

    db = db_name(doc)
    before = snapshot(server)
    server.run("postgres", "DROP DATABASE IF EXISTS %s WITH (FORCE);\nCREATE DATABASE %s;" % (db, db))
    fixture = FIXTURES_DIR / (path.stem + ".sql")
    fixture_errors = []
    if fixture.exists() and gate(file_exp, info) is None:
        _, _, err = server.run(db, fixture.read_text(encoding="utf-8"))
        fixture_errors = parse_errors(err)
    try:
        for b in blocks:
            exp = expectations.get(b.hash)
            res = {"doc": doc, "index": b.index, "line": b.line, "hash": b.hash,
                   "first_line": b.first_line(), "errors": []}
            reason = gate(file_exp, info) or gate(exp, info)
            if fixture_errors:
                res.update(status="FAIL", errors=[dict(e, message="fixture: " + e["message"])
                                                  for e in fixture_errors])
                results.append(res)
                continue
            if reason:
                res.update(status="SKIP", reason=reason)
                results.append(res)
                continue
            sql, offset = b.text, 0
            if exp and exp.prepare:
                # Same line numbers: the prefix goes on the block's first line
                sql = "PREPARE example_prepared AS " + sql
            if exp and exp.isolate:
                sql, offset = ISOLATE_BEGIN + sql + "\nROLLBACK;\n", 1
            target = db
            setup_err = ""
            cron_jobs = None
            if exp and exp.crondb:
                target = info["cron_db"]
                server.query("CREATE EXTENSION IF NOT EXISTS pg_cron", db=target)
                cron_jobs = set(server.query("SELECT jobid FROM cron.job", db=target))
            elif exp and (exp.fresh or exp.alone):
                target = db + "_fresh"
                server.run("postgres", "DROP DATABASE IF EXISTS %s WITH (FORCE);\n"
                                       "CREATE DATABASE %s;" % (target, target))
                if exp.alone and fixture.exists():
                    _, _, setup_err = server.run(target, fixture.read_text(encoding="utf-8"))
            t0 = time.time()
            _, _, err = server.run(target, sql)
            if parse_errors(setup_err):
                err = setup_err + err
            if cron_jobs is not None:
                for job in set(server.query("SELECT jobid FROM cron.job", db=target)) - cron_jobs:
                    server.query("SELECT cron.unschedule(%d)" % int(job), db=target)
            elif target != db:
                server.run("postgres", "DROP DATABASE IF EXISTS %s WITH (FORCE);" % target)
            res["seconds"] = round(time.time() - t0, 2)
            errors = parse_errors(err, offset)
            for e in errors:
                e["md_line"] = b.line + e["line"] - 1 if e["line"] > 0 else None
            res["errors"] = errors
            res["warnings"] = parse_warnings(err, offset)
            for w in res["warnings"]:
                w["md_line"] = b.line + w["line"] - 1 if w["line"] > 0 else None
            expected = exp.error if exp else None
            if expected is None:
                res["status"] = "FAIL" if errors else "PASS"
            elif not errors:
                res["status"] = "XPASS"
                res["reason"] = "expected an error: " + exp.reason
            elif unexpected_errors(errors, expected):
                res["status"] = "FAIL"
                res["errors"] = unexpected_errors(errors, expected)
                res["reason"] = "expected only SQLSTATE %s" % "/".join(expected)
            else:
                res["status"] = "XFAIL"
                res["reason"] = exp.reason
            results.append(res)
        if args.plpgsql_check:
            results_check = plpgsql_check(server, db, info)
            if results_check:
                results.append({"doc": doc, "status": "CHECK", "findings": results_check})
    finally:
        if not args.keep:
            cleanup(server, db, before)
    return results, [(k, expectations[k].lineno, exp_path) for k in stale]


PLPGSQL_FUNCTIONS = """
SELECT p.oid, p.oid::regprocedure,
       CASE WHEN p.prorettype = 'trigger'::regtype
            THEN coalesce((SELECT min(t.tgrelid::oid) FROM pg_trigger t WHERE t.tgfoid = p.oid), -1)
            ELSE 0 END
FROM pg_proc p
JOIN pg_language l ON l.oid = p.prolang AND l.lanname = 'plpgsql'
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%'
  AND p.prorettype <> 'event_trigger'::regtype
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
                  AND d.objid = p.oid AND d.deptype = 'e')
ORDER BY 2
"""


def plpgsql_check(server, db, info):
    """Errors plpgsql_check reports for the PL/pgSQL functions in db."""
    if "plpgsql_check" not in info["extensions"]:
        return []
    server.run(db, "CREATE EXTENSION IF NOT EXISTS plpgsql_check;")
    funcs = [l.split("|", 2) for l in server.query(PLPGSQL_FUNCTIONS, db=db)]
    sql = []
    for oid, name, relid in funcs:
        if relid == "-1":
            continue        # trigger function without a trigger: no relation to check against
        sql.append("SELECT %s, lineno, sqlstate, message FROM plpgsql_check_function_tb("
                   "%s, %s, fatal_errors => false) WHERE level = 'error';"
                   % (quote_literal(name), oid, relid))
    if not sql:
        return []
    _, out, err = server.run(db, "\n".join(sql), extra=("-A", "-t", "-F", "\t"))
    findings = []
    for line in out.splitlines():
        parts = line.split("\t", 3)
        if len(parts) == 4:
            findings.append({"function": parts[0], "line": parts[1], "sqlstate": parts[2],
                             "message": parts[3]})
    for e in parse_errors(err):
        findings.append({"function": "?", "line": "", "sqlstate": e["sqlstate"],
                         "message": "plpgsql_check failed: " + e["message"]})
    return findings


def quote_literal(text):
    return "'" + text.replace("'", "''") + "'"


def gate(exp, info):
    """Return a skip reason, or None when the block should run."""
    if exp is None:
        return None
    if exp.skip:
        return "skip: " + exp.reason
    if exp.crondb and not info.get("cron_db"):
        return "pg_cron is not loaded: " + exp.reason
    if exp.min_pg and info["major"] < exp.min_pg:
        return "needs PostgreSQL %s+: %s" % (exp.min_pg, exp.reason)
    if exp.max_pg and info["major"] >= exp.max_pg:
        return "only before PostgreSQL %s: %s" % (exp.max_pg, exp.reason)
    missing = [e for e in exp.needs if e not in info["extensions"]]
    if missing:
        return "extension not available: %s" % ", ".join(missing)
    return None


def list_blocks(paths):
    for path in paths:
        expectations, _ = load_expectations(path.name)
        for b in extract_blocks(path):
            exp = expectations.get(b.hash)
            mark = "" if not exp else "  [%s]" % exp.reason
            print("%s:%d\t#%d\t%s\t%s%s" % (path.name, b.line, b.index, b.hash, b.first_line(), mark))


def skill_file(name):
    """A path as given, or a file name looked up in the skill and its references."""
    for p in (Path(name), SKILL_DIR / name, SKILL_DIR / "references" / name):
        if p.exists():
            return p
    return Path(name)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="*", help="Markdown files or file names (default: SKILL.md and every reference file of skills/postgresql)")
    ap.add_argument("--container", help="run psql inside this Docker container")
    ap.add_argument("--psql", default="psql", help="psql command when --container is not used")
    ap.add_argument("--user", default=os.environ.get("PGUSER", "postgres"))
    ap.add_argument("--timeout", type=int, default=90, help="seconds per block (client side)")
    ap.add_argument("--json", help="write detailed results to this file")
    ap.add_argument("--list", action="store_true", help="list blocks with their hashes and exit")
    ap.add_argument("--strict", action="store_true", help="fail on stale expectations")
    ap.add_argument("--keep", action="store_true", help="keep the per-file databases")
    ap.add_argument("--lock-file", help="serialize concurrent runs against the same server "
                    "(default: a per-container file in the temp directory, removed afterwards)")
    ap.add_argument("--plpgsql-check", action="store_true",
                    help="report plpgsql_check errors for the functions each file creates")
    args = ap.parse_args()
    if not args.lock_file:
        args.lock_file = os.path.join(tempfile.gettempdir(), "pg-skill-sql-examples-%s.lock" % re.sub(
            r"[^A-Za-z0-9_.-]", "_", args.container or os.environ.get("PGHOST", "local")))

    if args.files:
        paths = [skill_file(f) for f in args.files]
    else:
        paths = [SKILL_DIR / "SKILL.md"] + sorted((SKILL_DIR / "references").glob("*.md"))
    for p in paths:
        if not p.exists():
            sys.exit("no such file: %s" % p)
    if args.list:
        list_blocks(paths)
        return 0

    lock = acquire_lock(args.lock_file)
    try:
        return run_all(args, paths)
    finally:
        # Unlink while still holding the lock: a waiting run then finds that its
        # file is gone and takes a new one (see acquire_lock).
        try:
            os.unlink(args.lock_file)
        except FileNotFoundError:
            pass
        lock.close()


def acquire_lock(path):
    while True:
        lock = open(path, "a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if os.stat(path).st_ino == os.fstat(lock.fileno()).st_ino:
                return lock
        except FileNotFoundError:
            pass
        lock.close()            # the previous holder removed it: start over


def run_all(args, paths):
    server = Server(args)
    try:
        major = int(server.query("SHOW server_version_num")[0]) // 10000
        exts = set(server.query("SELECT name FROM pg_available_extensions"))
        preload = server.query("SHOW shared_preload_libraries")
        cron_db = None
        if preload and "pg_cron" in preload[0]:
            cron_db = server.query("SHOW cron.database_name")[0]
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 2
    info = {"major": major, "extensions": exts, "cron_db": cron_db}
    print("PostgreSQL %d; %d extensions available%s" % (
        major, len(exts), "; pg_cron in database %s" % cron_db if cron_db else ""))
    if args.plpgsql_check and "plpgsql_check" not in exts:
        print("plpgsql_check is not available: --plpgsql-check does nothing")
    all_results, all_stale = [], []
    for path in paths:
        results, stale = run_file(server, path, info, args)
        all_results += results
        all_stale += stale
        counts = {}
        for r in results:
            if r["status"] != "CHECK":
                counts[r["status"]] = counts.get(r["status"], 0) + 1
        if results:
            summary = " ".join("%s=%d" % kv for kv in sorted(counts.items()))
            print("%-34s %s" % (path.name, summary))
        for r in results:
            for w in r.get("warnings", []):
                where = "line %s" % w["md_line"] if w.get("md_line") else "block"
                print("  WARNING %s:%d #%d [%s] %s %s: %s" % (
                    r["doc"], r["line"], r["index"], r["hash"], where, w["sqlstate"],
                    w["message"][:140]))
            for f in r.get("findings", []):
                print("  PLPGSQL_CHECK %s %s line %s %s: %s" % (
                    r["doc"], f["function"], f["line"], f["sqlstate"], f["message"][:140]))
            if r["status"] in ("FAIL", "XPASS"):
                print("  %s %s:%d #%d [%s] %s" % (r["status"], r["doc"], r["line"], r["index"],
                                                 r["hash"], r["first_line"]))
                for e in r["errors"][:3]:
                    where = "line %s" % e.get("md_line") if e.get("md_line") else "block"
                    print("      %s %s: %s" % (where, e["sqlstate"], e["message"][:160]))
                if r.get("reason"):
                    print("      %s" % r["reason"])

    totals = {}
    for r in all_results:
        if r["status"] != "CHECK":
            totals[r["status"]] = totals.get(r["status"], 0) + 1
    notes = ""
    n_warn = sum(len(r.get("warnings", [])) for r in all_results)
    n_check = sum(len(r.get("findings", [])) for r in all_results)
    if n_warn:
        notes += "; %d WARNING(s) reported above" % n_warn
    if args.plpgsql_check and "plpgsql_check" in info["extensions"]:
        notes += "; plpgsql_check: %d finding(s)" % n_check
    print("TOTAL (PostgreSQL %d): %s%s" % (
        major, " ".join("%s=%d" % kv for kv in sorted(totals.items())), notes))
    for key, lineno, exp_path in all_stale:
        print("STALE expectation %s:%d (%s): no block has this hash" % (
            exp_path.relative_to(ROOT), lineno, key))
    if args.json:
        Path(args.json).write_text(json.dumps({"major": major, "results": all_results,
                                               "stale": [[k, n, str(p)] for k, n, p in all_stale]},
                                              indent=1), encoding="utf-8")
    failed = totals.get("FAIL", 0) + totals.get("XPASS", 0)
    if failed or (args.strict and all_stale):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
