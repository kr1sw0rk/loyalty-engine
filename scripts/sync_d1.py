#!/usr/bin/env python3
"""Sync the canonical loyalty dataset into the Cloudflare D1 store that powers
loyalty.digid.cc, and refresh the static fallback JSON.

The website reads D1 through the Pages Worker (/api/providers, /api/parameters,
/api/normalized). D1 is therefore the single source of truth for the online
interface; the JSON files in web/loyalty.digid.cc/data/ are only a degraded
fallback for when the API is down.

Sources (in priority order):
  1. --providers / --parameters JSON files (crawler output), if given
  2. the checked-in seed files data/loyalty_providers.json + data/loyalty_parameters.json

Behaviour:
  - parameters: upsert by param_id (UNIQUE) - safe to re-run
  - providers:   insert-if-absent by (company_name, program_name); existing rows
                 are left alone so manual edits survive (--replace updates them)
  - writes batched INSERT statements through the D1 REST API
  - rewrites the fallback JSON from the live database afterwards

Credentials: CLOUDFLARE_API_TOKEN env var (1P "digid.cc API Token" in vault
"digid pay", item w5ivwnm42m3vqw4pc4ya3qw5vm). Never pass it on the command line.

Usage:
  python3 scripts/sync_d1.py --dry-run
  python3 scripts/sync_d1.py
  python3 scripts/sync_d1.py --providers new_providers.json --replace
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "2d49fef2c03a441eb1503823f72989af")
DATABASE_ID = os.environ.get("CF_D1_DATABASE_ID", "47b61c88-e0f5-4a82-ad1d-c80dbd727ef5")
API = "https://api.cloudflare.com/client/v4"

REPO = Path(__file__).resolve().parent.parent
WEB_DATA = REPO / "web" / "loyalty.digid.cc" / "data"
SEED_DATA = REPO / "data"
BATCH = 40  # rows per INSERT statement


def die(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    raise SystemExit(1)


def token() -> str:
    tok = os.environ.get("CLOUDFLARE_API_TOKEN") or os.environ.get("CF_API_TOKEN")
    if not tok:
        die(
            "CLOUDFLARE_API_TOKEN not set. Export it from 1Password first:\n"
            '  export CLOUDFLARE_API_TOKEN=$(op item get w5ivwnm42m3vqw4pc4ya3qw5vm '
            '--vault "digid pay" --fields credential --reveal)'
        )
    return tok


def d1(sql: str, params: list | None = None, tok: str | None = None) -> list:
    """Run one statement against D1; returns result rows."""
    tok = tok or token()
    body = {"sql": sql}
    if params:
        body["params"] = params
    req = urllib.request.Request(
        f"{API}/accounts/{ACCOUNT_ID}/d1/database/{DATABASE_ID}/query",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        method="POST",
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                payload = json.load(r)
            break
        except urllib.error.HTTPError as e:
            err = e.read().decode(errors="replace")
            if attempt == 3:
                die(f"D1 HTTP {e.code}: {err[:400]}")
            time.sleep(1.5 * (attempt + 1))
        except Exception as e:  # network hiccup
            if attempt == 3:
                die(f"D1 request failed: {e}")
            time.sleep(1.5 * (attempt + 1))
    if not payload.get("success"):
        die(f"D1 error: {payload.get('errors')}")
    return payload["result"][0]["results"]


def load_json(*candidates: Path) -> list:
    for p in candidates:
        if p and p.exists():
            with open(p) as f:
                data = json.load(f)
            if isinstance(data, dict):  # tolerate {"providers": [...]}
                for k in ("providers", "parameters", "data", "records"):
                    if k in data and isinstance(data[k], list):
                        data = data[k]
                        break
            return data if isinstance(data, list) else []
    return []


def norm(s) -> str:
    return " ".join((s or "").lower().split())


def dedupe_providers(rows: list) -> list:
    """Collapse duplicate (company_name, program_name) rows, richer row wins.

    D1 has no UNIQUE index on providers(company_name, program_name), so
    INSERT OR REPLACE does NOT dedupe - it appends. This is done in Python.
    """
    best: dict[tuple, dict] = {}
    for p in rows:
        key = (norm(p.get("company_name")), norm(p.get("program_name")))
        if not key[0] or not key[1]:
            continue
        rank = (
            1 if p.get("estimated_members") is not None else 0,
            1 if p.get("program_url") else 0,
            len(p.get("key_characteristics") or ""),
        )
        cur = best.get(key)
        if cur is None or rank > cur[0]:
            best[key] = (rank, p)
    return [p for _, p in best.values()]


def build_provider_inserts(rows: list, replace: bool) -> list[str]:
    """Chunked INSERT statements for providers, idempotent on (company, program).

    Guard: only rows NOT already present in D1 are inserted. Pass an existing-key
    set via `rows` items' '_exists' flag (set by main) or run with --replace to
    force an UPDATE-style path (see main).
    """
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    stmts, chunk = [], []
    for p in rows:
        if p.get("_exists"):
            continue
        company = (p.get("company_name") or "").strip()
        program = (p.get("program_name") or "").strip()
        sector = (p.get("sector") or "").strip()
        if not company or not program or not sector:
            continue
        vals = [
            company,
            program,
            p.get("program_url"),
            sector,
            p.get("region"),
            p.get("estimated_members"),
            p.get("key_characteristics"),
        ]
        chunk.append(vals)
    for i in range(0, len(chunk), BATCH):
        part = chunk[i : i + BATCH]
        tuples = ",\n".join(
            "(" + ", ".join(sq(v) for v in row) + ")" for row in part
        )
        stmts.append(
            f"{verb} INTO providers "
            "(company_name, program_name, program_url, sector, region, estimated_members, key_characteristics) "
            f"VALUES\n{tuples};"
        )
    return stmts


def build_parameter_inserts(rows: list) -> list[str]:
    stmts, chunk = [], []
    for p in rows:
        param_id = (p.get("param_id") or p.get("id") or "").strip()
        name = (p.get("name") or "").strip()
        category = (p.get("category") or "").strip()
        if not param_id or not name or not category:
            continue
        chunk.append(
            [
                param_id,
                name,
                category,
                p.get("description"),
                p.get("data_type"),
                p.get("benchmark_notes"),
            ]
        )
    for i in range(0, len(chunk), BATCH):
        part = chunk[i : i + BATCH]
        tuples = ",\n".join("(" + ", ".join(sq(v) for v in row) + ")" for row in part)
        stmts.append(
            "INSERT INTO parameters "
            "(param_id, name, category, description, data_type, benchmark_notes) "
            f"VALUES\n{tuples}\n"
            "ON CONFLICT(param_id) DO UPDATE SET "
            "name=excluded.name, category=excluded.category, "
            "description=excluded.description, data_type=excluded.data_type, "
            "benchmark_notes=excluded.benchmark_notes;"
        )
    return stmts


def sq(v) -> str:
    """SQL literal.

    Untrusted web content reaches this via text_preview/crawl_error, so strip
    control bytes and undecodable sequences before quoting. Without this, a
    binary or mis-decoded response produces a D1 400 "unrecognized token" and the
    whole chunk's write is lost.
    """
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        v = bytes(v).decode("utf-8", "replace")
    text = str(v)
    # Drop C0/C1 control characters except tab/newline, and any lone surrogates.
    text = "".join(ch for ch in text if ch in "\t\n" or ord(ch) >= 0x20)
    text = text.encode("utf-8", "replace").decode("utf-8", "replace")
    return "'" + text.replace("'", "''") + "'"


def write_fallback(tok: str) -> tuple[int, int]:
    """Mirror the live DB into the static JSON fallback files."""
    providers = d1(
        "SELECT id, company_name, program_name, program_url, sector, region, "
        "estimated_members, key_characteristics FROM providers "
        "ORDER BY estimated_members DESC",
        tok=tok,
    )
    parameters = d1(
        "SELECT id, param_id, name, category, description, data_type, benchmark_notes "
        "FROM parameters ORDER BY category, name",
        tok=tok,
    )
    WEB_DATA.mkdir(parents=True, exist_ok=True)
    (WEB_DATA / "loyalty_providers.json").write_text(json.dumps(providers, indent=2) + "\n")
    (WEB_DATA / "loyalty_parameters.json").write_text(json.dumps(parameters, indent=2) + "\n")
    return len(providers), len(parameters)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--providers", help="providers JSON (default: data/loyalty_providers.json)")
    ap.add_argument("--parameters", help="parameters JSON (default: data/loyalty_parameters.json)")
    ap.add_argument("--replace", action="store_true", help="overwrite existing provider rows")
    ap.add_argument("--dry-run", action="store_true", help="print statements, write nothing")
    ap.add_argument("--no-fallback", action="store_true", help="skip rewriting the fallback JSON")
    args = ap.parse_args()

    if args.providers:
        providers = load_json(Path(args.providers))
    else:
        providers = load_json(SEED_DATA / "loyalty_providers.json", WEB_DATA / "loyalty_providers.json")
    if args.parameters:
        parameters = load_json(Path(args.parameters))
    else:
        parameters = load_json(SEED_DATA / "loyalty_parameters.json", WEB_DATA / "loyalty_parameters.json")

    providers = dedupe_providers(providers)
    print(f"source providers: {len(providers)} (after dedupe)   parameters: {len(parameters)}")

    # Drop rows that already exist in D1 so re-runs are no-ops instead of duplicates.
    if not args.dry_run:
        tok = token()
        existing = d1(
            "SELECT company_name, program_name FROM providers", tok=tok
        )
        seen = {(norm(r["company_name"]), norm(r["program_name"])) for r in existing}
        fresh = 0
        for p in providers:
            if (norm(p.get("company_name")), norm(p.get("program_name"))) in seen:
                p["_exists"] = True
            else:
                fresh += 1
        print(f"already in D1: {len(providers) - fresh}   new: {fresh}")

    pstmts = build_provider_inserts(providers, args.replace)
    parstmts = build_parameter_inserts(parameters)

    if args.dry_run:
        print(f"would run {len(pstmts)} provider statement(s), {len(parstmts)} parameter statement(s)")
        for s in (pstmts[:1] + parstmts[:1]):
            print("-" * 60)
            print(s[:600])
        return 0

    before = d1("SELECT COUNT(*) c FROM providers", tok=tok)[0]["c"]
    pbefore = d1("SELECT COUNT(*) c FROM parameters", tok=tok)[0]["c"]

    for i, s in enumerate(parstmts, 1):
        d1(s, tok=tok)
        print(f"parameters batch {i}/{len(parstmts)} ok")
    for i, s in enumerate(pstmts, 1):
        d1(s, tok=tok)
        print(f"providers batch {i}/{len(pstmts)} ok")

    after = d1("SELECT COUNT(*) c FROM providers", tok=tok)[0]["c"]
    pafter = d1("SELECT COUNT(*) c FROM parameters", tok=tok)[0]["c"]
    print(f"providers {before} -> {after} (+{after - before})")
    print(f"parameters {pbefore} -> {pafter} (+{pafter - pbefore})")
    dupes = d1(
        "SELECT COUNT(*) c FROM (SELECT company_name, program_name, COUNT(*) n "
        "FROM providers GROUP BY 1,2 HAVING n>1)",
        tok=tok,
    )[0]["c"]
    print(f"duplicate groups in D1: {dupes}")

    if not args.no_fallback:
        np, npar = write_fallback(tok)
        print(f"fallback JSON refreshed: {np} providers, {npar} parameters")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
