#!/usr/bin/env python3
"""Apply a SQL migration to the Neon canonical DB.

Builds the connection from parts rather than the raw DSN — serverless DSNs carry
params (channel_binding=require) that some drivers misparse into a bogus host.

DSN resolution order: $LOYALTY_NEON_DSN, else 1P (env OP_SERVICE_ACCOUNT_TOKEN).

Usage:
  python3 scripts/apply_neon.py migrations/0001_canonical.sql
  python3 scripts/apply_neon.py --list
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import urllib.parse

ROLE_ENV = {
    "loyalty_crawler": "LOYALTY_NEON_CRAWLER_PASSWORD",
    "loyalty_publisher": "LOYALTY_NEON_PUBLISHER_PASSWORD",
}


def dsn() -> str:
    d = os.environ.get("LOYALTY_NEON_DSN", "").strip()
    if d:
        return d
    tok = os.environ.get("OP_SERVICE_ACCOUNT_TOKEN", "").strip()
    if not tok:
        out = subprocess.run(
            ["bash", "-lc", "grep -E '^OP_SERVICE_ACCOUNT_TOKEN=' ~/.hermes/.env | cut -d= -f2-"],
            capture_output=True, text=True,
        ).stdout.strip()
        tok = out
    if not tok:
        raise SystemExit("no LOYALTY_NEON_DSN and no OP_SERVICE_ACCOUNT_TOKEN")
    os.environ["OP_SERVICE_ACCOUNT_TOKEN"] = tok
    return subprocess.run(
        ["op", "item", "get", "cw5rj4yksanjcbr44qrzq7zvvq", "--vault", "digid.cc",
         "--fields", "notesPlain", "--reveal"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def connect(d=None, user=None, password=None):
    """Connect from parts, not the DSN string."""
    import psycopg

    d = d or dsn()
    u = urllib.parse.urlparse(d)
    return psycopg.connect(
        host=u.hostname,
        port=u.port or 5432,
        dbname=(u.path or "/neondb").lstrip("/"),
        user=user or u.username,
        password=password or urllib.parse.unquote(u.password or ""),
        sslmode="require",
        connect_timeout=20,
    )


def strip_comments(sql: str) -> str:
    """Remove -- line comments before splitting, so a leading comment block does
    not get glued onto the first statement and swallow it."""
    out = []
    for line in sql.splitlines():
        # Only strip a comment when the -- is not inside a quoted string.
        if line.lstrip().startswith("--"):
            continue
        out.append(line)
    return "\n".join(out)


def split_statements(sql: str) -> list[str]:
    """Split on semicolons outside of $$ blocks and string literals."""
    sql = strip_comments(sql)
    out, buf, i = [], [], 0
    in_dollar = in_str = False
    while i < len(sql):
        if not in_dollar and not in_str and sql.startswith("$$", i):
            in_dollar = True
            buf.append("$$")
            i += 2
            continue
        if in_dollar and sql.startswith("$$", i):
            in_dollar = False
            buf.append("$$")
            i += 2
            continue
        ch = sql[i]
        if not in_dollar and ch == "'" and not in_str:
            in_str = True
        elif not in_dollar and ch == "'" and in_str:
            in_str = False
        if ch == ";" and not in_dollar and not in_str:
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("file", nargs="?")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    if args.list:
        with connect() as cn, cn.cursor() as cur:
            cur.execute("SELECT schema_name FROM information_schema.schemata "
                        "WHERE schema_name IN ('staging','canonical') ORDER BY 1")
            print("schemas:", [r[0] for r in cur.fetchall()])
            cur.execute("SELECT table_schema||'.'||table_name FROM information_schema.tables "
                        "WHERE table_schema IN ('staging','canonical') ORDER BY 1")
            print("tables:", [r[0] for r in cur.fetchall()])
        return 0

    if not args.file:
        raise SystemExit("usage: apply_neon.py <migration.sql> | --list")

    sql = open(args.file).read()
    stmts = split_statements(sql)
    print(f"{len(stmts)} statement(s) in {args.file}")

    with connect() as cn:
        cn.autocommit = True
        with cn.cursor() as cur:
            ok = failed = 0
            for s in stmts:
                head = re.sub(r"\s+", " ", s)[:58]
                try:
                    cur.execute(s)
                    ok += 1
                    print(f"OK    {head}")
                except Exception as e:
                    failed += 1
                    print(f"FAIL  {head}\n      {str(e)[:200]}")
    print(f"\napplied={ok} failed={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
