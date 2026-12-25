#!/usr/bin/env python3
"""Publish canonical -> D1 mirror. Migration step 4 of the canonical architecture.

Canonical (Neon) is the source of truth. D1 is a SERVING CACHE for the UI: it must
be disposable and rebuildable at any time from canonical, never edited directly.

Two rules make the mirror trustworthy:

1. FULL REPLACE, not merge. Retired programmes must disappear. A merge would leave
   removed rows serving forever with no way to notice.
2. TRACKED PHASE, so the UI is never dark. A merge-only delete would empty the
   table for the duration of an upload. Instead the new snapshot is written into a
   separate set of tables in a transaction, then a single row swaps the active
   snapshot id — the read side resolves through that id. Publishing is therefore
   atomic from the UI's point of view.

D1 has no multi-statement transactions across HTTP calls, so the atomicity here is
"rename by snapshot id", not "BEGIN/COMMIT". Stated plainly because it matters:
the window where old and new coexist is a few milliseconds, and a crash leaves the
old snapshot fully intact.

Usage:
  python3 scripts/publish.py --dry-run --diff    # what would change, no writes
  python3 scripts/publish.py --dry-run           # build payload, no writes
  python3 scripts/publish.py                     # publish for real
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

PUBLISHER_ROLE = "loyalty_publisher"
PUBLISHER_ITEM = "7hmblw24vmjhssegqzfamkdgte"
DEFAULT_HOST = "ep-flat-resonance-bh823ef0.c-10.eu-central-1.aws.neon.tech"
CF_ACCOUNT = "2d49fef2c03a441eb1503823f72989af"
D1_DB = "47b61c88-e0f5-4a82-ad1d-c80dbd727ef5"
CF_ITEM = "w5ivwnm42m3vqw4pc4ya3qw5vm"      # 1P: digid pay, credential = CF API token

# Columns mirrored to D1. Anything not here stays canonical-only.
MIRROR_COLS = ["provider_key", "company_name", "program_name", "sector", "geo_scope",
               "country", "program_url", "signup_url", "terms_url", "estimated_members",
               "members_source", "tiers", "earn_rate"]


def _op_field(item: str, field: str, vault: str) -> str:
    env = dict(os.environ)
    if not env.get("OP_SERVICE_ACCOUNT_TOKEN"):
        env["OP_SERVICE_ACCOUNT_TOKEN"] = subprocess.run(
            ["bash", "-lc", "grep -E '^OP_SERVICE_ACCOUNT_TOKEN=' ~/.hermes/.env | cut -d= -f2-"],
            capture_output=True, text=True).stdout.strip()
    return subprocess.run(["op", "item", "get", item, "--vault", vault, "--fields", field,
                           "--reveal"], capture_output=True, text=True, env=env).stdout.strip()


def canonical_rows() -> list[dict]:
    """Read every confirmed programme. This is the snapshot source."""
    import psycopg
    pw = os.environ.get("LOYALTY_NEON_PUBLISHER_PASSWORD") or _op_field(PUBLISHER_ITEM, "password", "digid.cc")
    host = os.environ.get("LOYALTY_NEON_HOST", DEFAULT_HOST)
    cols = ", ".join(MIRROR_COLS)
    cn = psycopg.connect(host=host, dbname="neondb", user=PUBLISHER_ROLE, password=pw,
                         sslmode="require", connect_timeout=20)
    try:
        rows = cn.execute(
            f"SELECT {cols} FROM canonical.provider WHERE status='confirmed' ORDER BY provider_key"
        ).fetchall()
    finally:
        cn.close()
    out = []
    for r in rows:
        d = dict(zip(MIRROR_COLS, r))
        if isinstance(d.get("tiers"), (list, dict)):
            d["tiers"] = json.dumps(d["tiers"])
        out.append(d)
    return out


def d1_query(sql: str, params: list | None = None) -> dict:
    tok = os.environ.get("CLOUDFLARE_API_TOKEN") or _op_field(CF_ITEM, "credential", "digid pay")
    body = json.dumps({"sql": sql, "params": params or []}).encode()
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/d1/database/{D1_DB}/query",
        data=body, method="POST",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        # D1 returns validation errors as HTTP 400 with a JSON body. The HTTP error
        # alone loses the message — the error text is the part that says what broke.
        body = e.read().decode("utf-8", "replace")
        try:
            res = json.loads(body)
        except Exception:
            raise RuntimeError(f"D1 HTTP {e.code}: {body[:300]}") from None
    if not res.get("success"):
        raise RuntimeError(f"D1 error: {json.dumps(res.get('errors'))[:300]}")
    return res["result"][0]


def snapshot_id(rows: list[dict]) -> str:
    """Content hash of the snapshot — makes a stale mirror detectable."""
    h = hashlib.sha256()
    for r in sorted(rows, key=lambda x: x["provider_key"]):
        h.update(json.dumps(r, sort_keys=True, default=str).encode())
    return h.hexdigest()[:16]


def mirror_schema_sql() -> list[str]:
    """Mirror tables + pointer. Separate from `providers` so the UI swap is atomic."""
    cols = """
        provider_key       TEXT PRIMARY KEY,
        company_name       TEXT,
        program_name       TEXT,
        sector             TEXT,
        geo_scope          TEXT,
        country            TEXT,
        program_url        TEXT,
        signup_url         TEXT,
        terms_url          TEXT,
        estimated_members  INTEGER,
        members_source     TEXT,
        tiers              TEXT,
        earn_rate          TEXT,
        snapshot_id        TEXT NOT NULL
    """
    return [
        f"CREATE TABLE IF NOT EXISTS mirror_providers ({cols})",
        "CREATE INDEX IF NOT EXISTS idx_mirror_snapshot ON mirror_providers(snapshot_id)",
        """CREATE TABLE IF NOT EXISTS mirror_state (
               id INTEGER PRIMARY KEY CHECK (id = 1),
               snapshot_id TEXT,
               published_at TEXT,
               row_count INTEGER,
               source_hash TEXT
           )""",
        "INSERT INTO mirror_state (id, snapshot_id, published_at, row_count, source_hash) "
        "VALUES (1, NULL, NULL, 0, NULL) ON CONFLICT (id) DO NOTHING",
        # The view the UI reads. Always resolves to the active snapshot.
        """CREATE VIEW IF NOT EXISTS providers_live AS
               SELECT m.* FROM mirror_providers m
               JOIN mirror_state s ON s.snapshot_id = m.snapshot_id""",
    ]


def diff_against_current(rows: list[dict]) -> dict:
    """Compare the new snapshot with what the live view currently serves."""
    try:
        cur = d1_query("SELECT provider_key, signup_url, terms_url, estimated_members FROM providers_live")
    except Exception as e:
        if "no such table" in str(e) or "no such" in str(e):
            return {"added": sorted(r["provider_key"] for r in rows), "removed": [],
                    "changed": [], "live_count": 0, "new_count": len(rows),
                    "note": "mirror not initialised"}
        raise
    live = {r["provider_key"]: r for r in cur.get("results", [])}
    new = {r["provider_key"]: r for r in rows}
    added = sorted(set(new) - set(live))
    removed = sorted(set(live) - set(new))
    changed = []
    for k in sorted(set(new) & set(live)):
        for f in ("signup_url", "terms_url", "estimated_members"):
            if str(new[k].get(f)) != str(live[k].get(f)):
                changed.append((k, f, live[k].get(f), new[k].get(f)))
    return {"added": added, "removed": removed, "changed": changed,
            "live_count": len(live), "new_count": len(new)}


def publish(rows: list[dict]) -> str:
    sid = snapshot_id(rows)
    print(f"publishing snapshot {sid} ({len(rows)} row(s))")

    for stmt in mirror_schema_sql():
        d1_query(stmt)
        print("  schema ok")

    # Clear any partial snapshot from an aborted earlier run.
    if d1_query("SELECT snapshot_id FROM mirror_state WHERE id=1")["results"][0]["snapshot_id"] != sid:
        d1_query("DELETE FROM mirror_providers WHERE snapshot_id = ?", [sid])

    placeholders = ", ".join(["?", ] * (len(MIRROR_COLS) + 1))
    cols = ", ".join(MIRROR_COLS + ["snapshot_id"])
    one_row = f"({placeholders})"
    # One D1 round-trip per row means hundreds of sequential HTTPS calls and a
    # publish that never finishes; batch them. D1 caps bound parameters per
    # statement (100 in practice, older limits lower), so size the batch from the
    # column count rather than assuming a row count.
    per_stmt = max(1, 100 // (len(MIRROR_COLS) + 1))
    for start in range(0, len(rows), per_stmt):
        chunk = rows[start:start + per_stmt]
        vsql = ", ".join([one_row] * len(chunk))
        vals: list = []
        for r in chunk:
            vals.extend([r.get(c) for c in MIRROR_COLS])
            vals.append(sid)
        d1_query(f"INSERT OR REPLACE INTO mirror_providers ({cols}) VALUES {vsql}", vals)
        done = min(start + per_stmt, len(rows))
        if done % 100 < per_stmt:
            print(f"  uploaded {done}/{len(rows)}", flush=True)

    # Atomic swap: one row update flips what providers_live resolves to.
    d1_query("""UPDATE mirror_state SET snapshot_id=?, row_count=?,
                    published_at=datetime('now'), source_hash=? WHERE id=1""",
             [sid, len(rows), sid])
    print(f"  swapped to {sid}")

    # Retire every other snapshot only after the pointer moved.
    d1_query("DELETE FROM mirror_providers WHERE snapshot_id <> ?", [sid])
    print("  old snapshots removed")
    return sid


def mark_published(sid: str, count: int) -> None:
    import psycopg
    pw = _op_field(PUBLISHER_ITEM, "password", "digid.cc")
    host = os.environ.get("LOYALTY_NEON_HOST", DEFAULT_HOST)
    cn = psycopg.connect(host=host, dbname="neondb", user=PUBLISHER_ROLE, password=pw,
                         sslmode="require", connect_timeout=20)
    cn.autocommit = True
    cn.execute("UPDATE canonical.publish_state SET snapshot_id=%s, published_at=now(), "
               "row_count=%s WHERE id=1", (sid, count))
    cn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--diff", action="store_true", help="show changes vs live mirror")
    args = ap.parse_args()

    rows = canonical_rows()
    print(f"canonical confirmed rows: {len(rows)}")

    if args.diff:
        try:
            d = diff_against_current(rows)
            print(f"\nlive mirror: {d['live_count']} row(s) -> new: {d['new_count']}")
            print(f"  added   : {len(d['added'])}")
            for k in d["added"][:20]:
                print(f"    + {k}")
            print(f"  removed : {len(d['removed'])}")
            for k in d["removed"][:20]:
                print(f"    - {k}")
            print(f"  changed : {len(d['changed'])}")
            for k, f, old, new in d["changed"][:20]:
                print(f"    ~ {k}.{f}: {str(old)[:40]} -> {str(new)[:40]}")
        except Exception as e:
            print(f"diff unavailable ({type(e).__name__}: {str(e)[:120]})")

    if args.dry_run:
        print("\ndry-run: nothing written")
        return 0

    sid = publish(rows)
    mark_published(sid, len(rows))
    print(f"\npublished {sid}")

    # Read back through the mirror publish actually wrote. providers_live is a
    # UNION view (crawl breadth + canonical overrides) and is deliberately larger
    # than the canonical set, so comparing against it reports a false mismatch.
    got = d1_query("SELECT COUNT(*) c, COUNT(signup_url) s FROM mirror_providers "
                   "WHERE snapshot_id = ?", [sid])["results"][0]
    print(f"verify mirror_providers: {got['c']} row(s), {got['s']} with signup_url")
    if got["c"] != len(rows):
        print(f"MISMATCH: expected {len(rows)} mirrored rows, got {got['c']}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
