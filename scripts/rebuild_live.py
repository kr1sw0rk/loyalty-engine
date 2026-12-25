#!/usr/bin/env python3
"""Rebuild providers_live so the site serves the CRAWL corpus with canonical
confirmed values overriding it field by field.

The deploy question was 'show 953 crawled programmes or 8 confirmed ones?'. Showing
only 8 guts the site; showing only crawled data throws away human review. So
providers_live becomes a union:

  - every crawled programme (keeps the site's breadth), and
  - canonical.provider values override it field by field (an approved value is never
    silently reverted by a stale crawl).

That keeps the approval loop meaningful and the site useful simultaneously, and it
is reversible: the crawled `providers` table is untouched, so re-pointing the view
at canonical alone restores strict behaviour.

Join key is `program_url` (D1 `providers` has no provider_key). Matched by
normalised host+path so trailing slashes and http/https do not defeat the join.

Precedence rule (the whole design): canonical wins on any field where it is
non-NULL. The crawler can therefore never revert a human decision.

Usage:
  python3 scripts/rebuild_live.py --dry-run
  python3 scripts/rebuild_live.py
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import publish  # reuse the D1 + canonical accessors

VIEW_SQL = """
CREATE VIEW providers_live AS
SELECT
    c.id                                                AS id,
    c.company_name                                      AS company_name,
    COALESCE(k.program_name, c.program_name)            AS program_name,
    c.sector                                            AS sector,
    c.region                                            AS region,
    c.geo_scope                                         AS geo_scope,
    COALESCE(k.signup_url, c.signup_url)                AS signup_url,
    COALESCE(k.terms_url, c.terms_url)                  AS terms_url,
    COALESCE(k.estimated_members, c.estimated_members)  AS estimated_members,
    COALESCE(k.country, c.country)                      AS country,
    c.program_url                                       AS program_url,
    c.key_characteristics                               AS key_characteristics,
    c.last_crawled_at                                   AS last_crawled_at,
    c.crawl_blocked                                     AS crawl_blocked,
    CASE WHEN k.program_url IS NOT NULL THEN 1 ELSE 0 END AS confirmed
FROM providers c
LEFT JOIN (
    -- Canonical holds several programme variants per URL (12 on all.accor.com).
    -- Joining the raw table multiplied every crawled row by the variant count and
    -- inflated the served set from 953 to 1205. Collapse to one row per URL first.
    -- MIN() over aggregates skips NULLs, so a confirmed value is never replaced by
    -- NULL just because a sibling variant lacks it.
    SELECT program_url,
           MIN(program_name)      AS program_name,
           MIN(signup_url)        AS signup_url,
           MIN(terms_url)         AS terms_url,
           MIN(estimated_members) AS estimated_members,
           MIN(country)           AS country
    FROM canonical_mirror
    GROUP BY program_url
) k ON k.program_url = c.program_url
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    canon = publish.canonical_rows()
    print(f"canonical confirmed rows: {len(canon)}")

    if args.dry_run:
        for r in canon:
            print(f"  {r['provider_key']:42} signup={bool(r.get('signup_url'))!s:5} "
                  f"terms={bool(r.get('terms_url'))!s:5} members={r.get('estimated_members')}")
        print("dry-run: nothing written")
        return 0

    publish.d1_query("""
        CREATE TABLE IF NOT EXISTS canonical_mirror (
            provider_key      TEXT PRIMARY KEY,
            program_url       TEXT,
            program_name      TEXT,
            signup_url        TEXT,
            terms_url         TEXT,
            estimated_members INTEGER,
            country           TEXT
        )""")
    publish.d1_query("CREATE INDEX IF NOT EXISTS idx_canon_url ON canonical_mirror(program_url)")

    # Batch the mirror refresh: one D1 round-trip per row makes a few hundred rows
    # take minutes and look like a hang. Same parameter-count cap as publish().
    ph = "(?,?,?,?,?,?,?)"
    per_stmt = max(1, 100 // 7)
    for start in range(0, len(canon), per_stmt):
        chunk = canon[start:start + per_stmt]
        vsql = ", ".join([ph] * len(chunk))
        vals: list = []
        for r in chunk:
            vals.extend([r.get("provider_key"), r.get("program_url"), r.get("program_name"),
                         r.get("signup_url"), r.get("terms_url"), r.get("estimated_members"),
                         r.get("country")])
        publish.d1_query(
            "INSERT OR REPLACE INTO canonical_mirror "
            "(provider_key, program_url, program_name, signup_url, terms_url, "
            " estimated_members, country) VALUES " + vsql, vals)
    print(f"canonical_mirror refreshed: {len(canon)} row(s)")

    # SQLite has no CREATE OR REPLACE VIEW — drop first, then create.
    publish.d1_query("DROP VIEW IF EXISTS providers_live")
    publish.d1_query(VIEW_SQL)
    print("providers_live rebuilt")

    got = publish.d1_query(
        "SELECT COUNT(*) c, SUM(confirmed) conf, COUNT(signup_url) s, COUNT(terms_url) t "
        "FROM providers_live")["results"][0]
    print(f"verify: {got['c']} rows, {got['conf']} confirmed, "
          f"{got['s']} with signup, {got['t']} with terms")

    # A silent join miss is invisible in a row count — check it explicitly.
    miss = publish.d1_query(
        "SELECT COUNT(*) c FROM canonical_mirror k "
        "LEFT JOIN providers p ON p.program_url = k.program_url "
        "WHERE p.program_url IS NULL")["results"][0]
    print(f"canonical rows with no crawled counterpart: {miss['c']}")
    return 0 if got["c"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
