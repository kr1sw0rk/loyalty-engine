#!/usr/bin/env python3
"""Dual-write: mirror crawl results into Neon `staging.observation`.

The crawler role (`loyalty_crawler`) can INSERT here and nothing else — it cannot
read or write `canonical.*`. That is the whole point: these rows are *suggestions*
for human review, never truths. D1 keeps serving the UI unchanged, so this is
purely additive and safe to run alongside the existing D1 write.

Design notes that matter:

* Observation identity is (provider_key, content_hash). An unchanged page re-crawled
  tomorrow produces the same hash and the INSERT is a no-op, so the review queue
  does not refill with duplicates. A page with no usable hash (error, empty body)
  is skipped rather than queued.
* `provider_key` is the stable slug. D1 still keys providers by integer id, so the
  slug is derived deterministically here — and the D1 id is carried in the payload
  so a row can be traced across both systems during migration.
* Failure NEVER fails the crawl. If Neon is unreachable the D1 write still stands;
  the caller records the error and continues. Losing a suggestion is acceptable,
  losing a crawl is not.

Usage:
  python3 scripts/stage_neon.py --records web/loyalty.digid.cc/data/crawl_runs/crawl_*.json
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import urllib.parse

try:
    import psycopg
except ImportError:  # staging is optional; never hard-fail a crawl over it
    psycopg = None

CRAWLER_ROLE = "loyalty_crawler"
CRAWLER_ITEM = "36ppv6bfeojzw7yz5csxzf6qxq"   # 1P: Loyalty.Engine - Neon canonical (crawler role)


def provider_key(rec: dict) -> str:
    """Stable slug. Prefer the company slug, qualified by programme when ambiguous."""
    def slug(s: str) -> str:
        s = (s or "").lower()
        s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
        return s[:60]

    company = slug(rec.get("company_name"))
    program = slug(rec.get("program_name"))
    return f"{company}/{program}" if program else company


def connection():
    """Connect as the crawler role. Returns None when staging is not configured."""
    if psycopg is None:
        return None
    item = os.environ.get("LOYALTY_CRAWLER_ITEM", CRAWLER_ITEM)
    op_tok = os.environ.get("OP_SERVICE_ACCOUNT_TOKEN", "")
    if op_tok:
        env = dict(os.environ)
    else:
        env = dict(os.environ)
        env["OP_SERVICE_ACCOUNT_TOKEN"] = subprocess.run(
            ["bash", "-lc", "grep -E '^OP_SERVICE_ACCOUNT_TOKEN=' ~/.hermes/.env | cut -d= -f2-"],
            capture_output=True, text=True).stdout.strip()

    def field(name: str) -> str:
        r = subprocess.run(["op", "item", "get", item, "--vault", "digid.cc",
                            "--fields", name, "--reveal"],
                           capture_output=True, text=True, env=env)
        return r.stdout.strip()

    host = os.environ.get("LOYALTY_NEON_HOST", "")
    pw = os.environ.get("LOYALTY_NEON_CRAWLER_PASSWORD", "")
    if not (host and pw):
        # Recover host from the publisher/crawler item notes is fragile; the host is
        # stable and public. Keep it in env, and fall back to the stored default.
        host = host or "ep-flat-resonance-bh823ef0.c-10.eu-central-1.aws.neon.tech"
        pw = pw or field("password")
    if not pw:
        return None
    try:
        return psycopg.connect(host=host, port=5432, dbname="neondb",
                               user=CRAWLER_ROLE, password=pw, sslmode="require",
                               connect_timeout=15)
    except Exception as e:
        print(f"staging connect failed: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr)
        return None


INSERT_SQL = """
INSERT INTO staging.observation
    (provider_key, source, http_status, content_hash, payload, crawl_run_id, observed_at)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (provider_key, content_hash) DO NOTHING
"""

# SHA-256 of the empty string. A record carrying this "succeeded" but produced no
# text, so there is nothing to review — queuing it would train the reviewer to
# ignore the queue. Seen on real runs where the page rendered client-side only.
EMPTY_HASH = "e3b0c44298fc1c14"[:16]


def is_reviewable(rec: dict) -> bool:
    """An observation is worth a human's attention only if it carries real content."""
    h = (rec.get("crawl_hash") or "")[:16]
    if not h or h.startswith(EMPTY_HASH):
        return False
    if not (rec.get("text_preview") or "").strip():
        return False
    return True


def _clean(s) -> str:
    """Strip characters Postgres text cannot hold.

    Untrusted page text is the payload, and it arrives with raw bytes, NULs and
    control characters. A single \\u0000 in one record aborts the entire chunk
    transaction, so the sanitising has to happen here — in the payload builder —
    rather than in each caller, because callers multiply and one will forget.
    """
    if s is None:
        return ""
    if isinstance(s, bytes):
        s = s.decode("utf-8", "replace")
    s = s.replace("\x00", " ")
    # C0/C1 controls other than tab and newline, which are harmless in text.
    return "".join(ch for ch in s if ch in "\t\n" or not ("\x00" <= ch <= "\x1f" or "\x7f" <= ch <= "\x9f"))


def stage(records: list[dict], run_id: str | None = None) -> tuple[int, int]:
    """Write observations. Returns (inserted, skipped). Never raises."""
    cn = connection()
    if cn is None:
        return (0, len(records))

    inserted = skipped = 0
    try:
        cn.autocommit = False
        with cn.cursor() as cur:
            for r in records:
                if not is_reviewable(r):
                    skipped += 1
                    continue
                payload = {
                    "d1_provider_id": r.get("provider_id"),
                    "company_name": _clean(r.get("company_name")),
                    "program_name": _clean(r.get("program_name")),
                    "sector": _clean(r.get("sector")),
                    "program_url": _clean(r.get("program_url")),
                    "signup_url": _clean(r.get("signup_url")),
                    "terms_url": _clean(r.get("terms_url")),
                    "estimated_members": r.get("estimated_members"),
                    "country": _clean(r.get("country_detected") or r.get("country")),
                    "geo_scope": _clean(r.get("geo_scope")),
                    "fetch_via": _clean(r.get("fetch_via")),
                    # Truncated on purpose: staging is a review queue, not an archive.
                    "text_preview": _clean(r.get("text_preview"))[:2500],
                }
                # A row that still cannot be encoded must not take the chunk with it,
                # and a failed statement poisons the transaction until rollback — so
                # wrap each insert in a savepoint rather than just catching the error.
                try:
                    cur.execute("SAVEPOINT obs_row")
                    cur.execute(INSERT_SQL, (
                        _clean(provider_key(r)),
                        _clean(r.get("fetch_via")) or "direct",
                        r.get("crawl_status"),
                        r.get("crawl_hash"),
                        json.dumps(payload),
                        run_id or _clean(r.get("crawled_at")),
                        r.get("crawled_at"),
                    ))
                    cur.execute("RELEASE SAVEPOINT obs_row")
                except Exception as e:
                    cur.execute("ROLLBACK TO SAVEPOINT obs_row")
                    skipped += 1
                    print(f"  row {r.get('provider_id')} skipped: {type(e).__name__}", file=sys.stderr)
                    continue
                if cur.rowcount:
                    inserted += 1
                else:
                    skipped += 1
        cn.commit()
    except Exception as e:
        print(f"staging write failed: {type(e).__name__}: {str(e)[:160]}", file=sys.stderr)
        try:
            cn.rollback()
        except Exception:
            pass
        return (0, len(records))
    finally:
        try:
            cn.close()
        except Exception:
            pass
    return (inserted, skipped)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--records", nargs="+", required=True, help="crawl_*.json files or globs")
    ap.add_argument("--run-id", default=None)
    args = ap.parse_args()

    files: list[str] = []
    for pat in args.records:
        files.extend(sorted(glob.glob(pat)) or [pat])

    total_ins = total_skip = 0
    for f in files:
        try:
            recs = json.load(open(f))
        except Exception as e:
            print(f"{f}: unreadable ({e})")
            continue
        if isinstance(recs, dict):
            recs = [recs]
        ins, skip = stage(recs, args.run_id)
        total_ins += ins
        total_skip += skip
        print(f"{os.path.basename(f)}: inserted={ins} skipped={skip}")

    print(f"\ntotal inserted={total_ins} skipped={total_skip} files={len(files)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
