#!/usr/bin/env python3
"""Check the links in this skill's Markdown files.

By default only links inside the repository are checked, offline: relative
file links must point to existing files, and #anchors must match a heading
(GitHub slug rules) in the target file. With --external, http(s) links are
also requested; sites that refuse automated clients (401/403/429) are
reported as warnings, not failures.
"""

import argparse
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
LINK_RE = re.compile(r"(?<!\\)!?\[(?:[^\]\\]|\\.)*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
REF_DEF_RE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s+.*)?$")
HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
HTML_ANCHOR_RE = re.compile(r"<a\s+(?:name|id)=\"([^\"]+)\"", re.I)


def strip_code(lines):
    """Yield (line_number, text) for lines outside fenced code, inline code removed."""
    fence = None
    for n, line in enumerate(lines, 1):
        m = FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not line.strip()[len(marker):].strip():
                fence = None
            continue
        if fence is None:
            yield n, re.sub(r"`[^`]*`", "", line)


def github_slug(text):
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)          # images
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)       # links -> text
    text = re.sub(r"<[^>]+>", "", text)                       # inline HTML
    text = text.replace("`", "").replace("*", "")
    text = text.lower()
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in "-_ " or cat[0] in ("L", "N") or cat in ("Mn", "Mc", "Me"):
            out.append(ch)
    return "".join(out).replace(" ", "-")


def anchors(path, cache={}):
    if path not in cache:
        found, counts = set(), {}
        lines = path.read_text(encoding="utf-8").splitlines()
        fence = None
        for line in lines:
            m = FENCE_RE.match(line)
            if m:
                if fence is None:
                    fence = m.group(1)
                elif m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                    fence = None
                continue
            if fence:
                continue
            h = HEADING_RE.match(line)
            if h:
                slug = github_slug(h.group(2))
                n = counts.get(slug, 0)
                counts[slug] = n + 1
                found.add(slug if n == 0 else "%s-%d" % (slug, n))
            for a in HTML_ANCHOR_RE.findall(line):
                found.add(a)
        cache[path] = found
    return cache[path]


def check_external(url, timeout):
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "markdown-link-check"})
    for method in ("HEAD", "GET"):
        req.method = method
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, None
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code in (403, 405, 501):
                continue
            return e.code, None
        except Exception as e:  # DNS errors, timeouts, TLS problems
            if method == "HEAD":
                continue
            return None, str(e)
    return None, "no response"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="*", help="Markdown files (default: the repository root and everything under skills/)")
    ap.add_argument("--external", action="store_true", help="also request http(s) links")
    ap.add_argument("--timeout", type=int, default=15)
    args = ap.parse_args()
    files = [Path(f).resolve() for f in args.files] or sorted(ROOT.glob("*.md")) + sorted((ROOT / "skills").rglob("*.md"))

    errors, warnings, external = [], [], {}
    for md in files:
        rel = os.path.relpath(md, ROOT)
        lines = md.read_text(encoding="utf-8").splitlines()
        for n, text in strip_code(lines):
            targets = LINK_RE.findall(text)
            m = REF_DEF_RE.match(text)
            if m:
                targets.append(m.group(1))
            for target in targets:
                where = "%s:%d" % (rel, n)
                if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I):
                    if target.startswith(("http://", "https://")):
                        external.setdefault(target, []).append(where)
                    continue
                path_part, _, frag = target.partition("#")
                dest = (md.parent / path_part).resolve() if path_part else md
                if not dest.exists():
                    errors.append("%s: missing file %s" % (where, target))
                    continue
                if frag and dest.suffix == ".md" and frag not in anchors(dest):
                    errors.append("%s: no heading for #%s in %s" % (where, frag, os.path.relpath(dest, ROOT)))

    if args.external:
        for url, wheres in sorted(external.items()):
            status, problem = check_external(url, args.timeout)
            if status is not None and status < 400:
                continue
            msg = "%s: %s -> %s" % (wheres[0], url, status or problem)
            (warnings if status in (401, 403, 429) else errors).append(msg)

    for w in warnings:
        print("WARN  " + w)
    for e in errors:
        print("ERROR " + e)
    print("%d files, %d internal problems%s" % (
        len(files), len(errors), ", %d external links checked" % len(external) if args.external else ""))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
