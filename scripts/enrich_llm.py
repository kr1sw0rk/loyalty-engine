#!/usr/bin/env python3
"""LLM enrichment pass — fills fields a regex crawl cannot extract.

Targets, in value order:
  estimated_members   published programme size (the field that makes the benchmark
                      table meaningful; only 20 of 953 rows had it)
  tiers               membership tier names, in ascending order
  earn_rate           headline points-per-currency-unit or points-per-dollar
  signup_url          only when the crawler found none
  terms_url           only when the crawler found none

Input per provider is the crawler's stored `text_preview` (plus terms text when
captured) — never the raw HTML, so token cost stays bounded. Every row still goes
through one JSON-mode call, so a run is a predictable token cost.

Model: a LiteLLM lane via the OpenAI-compatible gateway (default deepseek-v4.1-flash
on the paid CommandCode lane). NEVER MiMo/DeepSeek-direct for the main lane per
standing policy; the gateway handles lane selection.

Usage:
  export LITELLM_BASE_URL=http://100.64.0.8:4000
  export LITELLM_API_KEY=<1P: LiteLLM master or virtual key>
  python3 scripts/enrich_llm.py --limit 25 --dry-run
  python3 scripts/enrich_llm.py --limit 25
  python3 scripts/enrich_llm.py --limit 25 --model glm-5.3-flash-cc
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from crawl_rolling import cf_direct  # noqa: E402
from sync_d1 import d1, sq  # noqa: E402

DEFAULT_MODEL = "deepseek-v4.1-flash-cc"

SYSTEM = """You extract structured facts about loyalty programmes from scraped page text.
Return ONLY a JSON object. Use null for any field the text does not support.
Never guess a number: if the text does not state a membership count, return null.
Fields:
  estimated_members: integer or null. Programme size (members/enrolments). Ignore
    unrelated counts (number of partners, hotels, destinations, employees).
  tiers: array of tier names in ascending order, or [].
  earn_rate: short string like "5 points per USD" or null.
  signup_url: absolute URL for joining/enrolling, or null.
  terms_url: absolute URL for the programme terms/conditions, or null.
  country: ISO 3166-1 alpha-2 the page is scoped to, "GLOBAL" if worldwide, or null.
  confidence: 0.0-1.0 for estimated_members specifically.
"""


def gateway() -> tuple[str, str]:
    base = os.environ.get("LITELLM_BASE_URL", "http://100.64.0.8:4000").rstrip("/")
    key = os.environ.get("LITELLM_API_KEY", "")
    if not key:
        raise SystemExit("LITELLM_API_KEY not set (1P: LiteLLM master key)")
    return base, key


def call_llm(base: str, key: str, model: str, prompt: str, timeout: int = 120) -> dict:
    body = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "max_tokens": 600,
    }).encode()
    req = urllib.request.Request(
        f"{base}/v1/chat/completions", data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = json.load(r)
    content = payload["choices"][0]["message"]["content"]
    return json.loads(content)


def fetch_batch(limit: int, only_missing: bool) -> list[dict]:
    cf_direct()
    # text_preview lives on crawled_data, not providers — join the newest crawl row.
    where = "WHERE c.text_preview IS NOT NULL AND length(c.text_preview) > 200"
    if only_missing:
        where += " AND (p.estimated_members IS NULL OR p.estimated_members = 0)"
    sql = (
        "SELECT p.id, p.company_name, p.program_name, p.sector, p.country, p.geo_scope, "
        "p.program_url, p.signup_url, p.terms_url, p.estimated_members, "
        "substr(c.text_preview, 1, 6000) AS txt "
        "FROM providers p "
        "JOIN crawled_data c ON c.provider_id = p.id "
        f"{where} "
        "AND c.id = (SELECT MAX(c2.id) FROM crawled_data c2 WHERE c2.provider_id = p.id) "
        "ORDER BY (p.estimated_members IS NOT NULL), p.id "
        f"LIMIT {int(limit)}"
    )
    return d1(sql)


def build_prompt(p: dict) -> str:
    return (
        f"Company: {p['company_name']}\n"
        f"Programme: {p['program_name']}\n"
        f"Sector: {p.get('sector') or 'unknown'}\n"
        f"Page URL: {p.get('program_url') or ''}\n"
        f"Country scope: {p.get('country') or 'unknown'}\n\n"
        f"--- PAGE TEXT ---\n{p.get('txt') or ''}"
    )


def sanitise(rec: dict, p: dict) -> dict:
    """Drop anything the model hallucinated past the schema."""
    out: dict = {}

    m = rec.get("estimated_members")
    if isinstance(m, (int, float)) and 100 <= m <= 2_000_000_000:
        out["estimated_members"] = int(m)

    tiers = rec.get("tiers")
    if isinstance(tiers, list) and all(isinstance(t, str) for t in tiers):
        cleaned = [t.strip()[:60] for t in tiers if t and t.strip()][:12]
        if cleaned:
            out["tiers"] = cleaned

    er = rec.get("earn_rate")
    if isinstance(er, str) and 3 <= len(er) <= 80:
        out["earn_rate"] = er.strip()

    for field in ("signup_url", "terms_url"):
        v = rec.get(field)
        if isinstance(v, str) and re.match(r"^https?://", v) and not p.get(field):
            out[field] = v[:400]

    return out


def write_front(p: dict, clean: dict) -> None:
    """Persist LLM fields to the static front-end JSON the site reads."""
    path = Path("web/loyalty.digid.cc/data/llm_enrichment.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError:
            data = {}
    data[str(p["id"])] = clean
    path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=25)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--all", action="store_true", help="also re-enrich rows that have members")
    args = ap.parse_args()

    batch = fetch_batch(args.limit, only_missing=not args.all)
    print(f"{len(batch)} row(s) to enrich with {args.model}")
    if not batch:
        return 0

    if args.dry_run:
        print(build_prompt(batch[0])[:600])
        return 0

    base, key = gateway()
    ok = changed = failed = 0
    for i, p in enumerate(batch, 1):
        label = f"[{i}/{len(batch)}] {p['company_name']} / {p['program_name']}"
        try:
            rec = call_llm(base, key, args.model, build_prompt(p))
        except Exception as e:
            failed += 1
            print(f"{label} -> ERROR {str(e)[:120]}")
            continue
        clean = sanitise(rec, p)
        ok += 1
        if clean:
            changed += 1
            sets = [f"{k} = {sq(json.dumps(v) if isinstance(v, list) else v)}" for k, v in clean.items()
                    if k in ("estimated_members", "signup_url", "terms_url")]
            if sets:
                cf_direct()
                d1(f"UPDATE providers SET {', '.join(sets)} WHERE id = {int(p['id'])};")
            write_front(p, clean)
        print(f"{label} -> {json.dumps(clean)[:180]}")
        time.sleep(0.4)

    print(f"\nenriched={ok} updated={changed} failed={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
