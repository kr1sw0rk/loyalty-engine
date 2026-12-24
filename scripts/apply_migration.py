#!/usr/bin/env python3
"""Apply a .sql migration to the live loyalty-engine D1 database.

D1's REST /query endpoint accepts ONE statement per call, so a multi-statement
migration file is split on semicolons at statement boundaries (quotes and
comments respected). Statements that fail because the column already exists are
reported as SKIP, not as an error, so the migration is re-runnable.

Usage:
  export CLOUDFLARE_API_TOKEN=$(op item get w5ivwnm42m3vqw4pc4ya3qw5vm \
      --vault "digid pay" --fields credential --reveal)
  python3 scripts/apply_migration.py web/loyalty.digid.cc/schema_geo.sql
  python3 scripts/apply_migration.py --dry-run web/loyalty.digid.cc/schema_geo.sql
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "2d49fef2c03a441eb1503823f72989af")
DATABASE_ID = os.environ.get("CF_D1_DATABASE_ID", "47b61c88-e0f5-4a82-ad1d-c80dbd727ef5")


def split_sql(text: str) -> list[str]:
    """Split a .sql file into statements, ignoring ';' inside strings/comments."""
    stmts, buf = [], []
    i, n = 0, len(text)
    in_s = in_d = False
    while i < n:
        c = text[i]
        if not in_s and not in_d and text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if c == "'" and not in_d:
            in_s = not in_s
        elif c == '"' and not in_s:
            in_d = not in_d
        elif c == ";" and not in_s and not in_d:
            s = "".join(buf).strip()
            if s:
                stmts.append(s)
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def run(sql: str, tok: str) -> dict:
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/d1/database/{DATABASE_ID}/query",
        data=json.dumps({"sql": sql}).encode(),
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"success": False, "errors": [e.read().decode(errors="replace")[:400]]}


def main() -> int:
    argv = [a for a in sys.argv[1:] if a != "--dry-run"]
    dry = "--dry-run" in sys.argv
    if not argv:
        print("usage: apply_migration.py [--dry-run] <file.sql>", file=sys.stderr)
        return 2
    text = Path(argv[0]).read_text()
    stmts = split_sql(text)
    print(f"{len(stmts)} statement(s) in {argv[0]}")

    if dry:
        for s in stmts:
            print("---", re.sub(r"\s+", " ", s)[:110])
        return 0

    tok = os.environ.get("CLOUDFLARE_API_TOKEN") or os.environ.get("CF_API_TOKEN")
    if not tok:
        print("CLOUDFLARE_API_TOKEN not set", file=sys.stderr)
        return 1

    applied = skipped = failed = 0
    for s in stmts:
        res = run(s, tok)
        first = re.sub(r"\s+", " ", s)[:70]
        if res.get("success"):
            applied += 1
            print(f"OK    {first}")
            continue
        msg = json.dumps(res.get("errors"))[:200]
        if "duplicate column name" in msg or "already exists" in msg:
            skipped += 1
            print(f"SKIP  {first}")
        else:
            failed += 1
            print(f"FAIL  {first}\n      {msg}")
    print(f"\napplied={applied} skipped={skipped} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
