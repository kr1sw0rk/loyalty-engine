#!/usr/bin/env python3
"""Loyalty Engine crawler — geo-aware, D1-direct, rolling 60/day.

What it does per run:
  1. Picks the next N providers whose `last_crawled_at` is NULL or oldest
     (rolling queue — the whole corpus cycles continuously at N/day).
  2. Fetches each programme's signup page, terms page and programme page through
     ScrapingBee (premium_proxy, geo-targeted country code).
  3. Extracts signup_url / terms_url / country / geo_scope, plus the text the
     LLM analyser needs.
  4. Writes rows to D1 (crawled_data) and updates providers.last_crawled_at
     and providers.crawl_hash so re-runs are idempotent and resumable.
  5. Emits a JSON handoff file for analyze.py (LLM field extraction).

Geographic handling: a programme offered in several countries with different
signup flows/terms is a SEPARATE providers row per country (identity =
company_name, program_name, country). Discovery is keyed on
(company_name, program_name, country); the crawler never invents a country,
it records what it detected and flags variants for review.

Usage:
  export SCRAPINGBEE_API_KEY=...            # or --key-from-1p
  export CLOUDFLARE_API_TOKEN=...
  python3 scripts/crawl_rolling.py --limit 60 --dry-run
  python3 scripts/crawl_rolling.py --limit 60
  python3 scripts/crawl_rolling.py --limit 60 --egress http://127.0.0.1:8888
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync_d1 import ACCOUNT_ID, DATABASE_ID, d1, norm, sq, token  # noqa: E402

try:
    from fetch_lanes import fetch_paid  # noqa: E402
except ImportError:  # paid lane optional
    def fetch_paid(url, country="us", timeout=90):
        return None

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "web" / "loyalty.digid.cc" / "data" / "crawl_runs"
SB_URL = "https://app.scrapingbee.com/api/v1/"

# Region -> ScrapingBee country_code (ISO alpha-2 lower). Keeps the crawl
# representative of what a local user actually sees.
GEO_COUNTRY = {
    "EEA": "de", "EU": "de", "CH": "ch", "UK": "gb", "US": "us", "CA": "ca",
    "APAC": "sg", "LATAM": "br", "MEA": "ae", "GLOBAL": "us",
}

BLOCKED_RETRY_DAYS = 14  # slow lane for sites that 403 a datacenter IP
CRAWLED_REVISIT_DAYS = 30  # steady-state cadence for a programme that crawled fine

# Hard ceiling on one provider's entire fetch attempt. Per-request timeouts are not
# enough: urllib's timeout covers the connect, but a hostile or firewalled host can
# hold a SYN or trickle bytes for far longer than the sweep can afford. A chunk of
# 120 providers at 3s each assumes every fetch terminates; one provider with no
# ceiling stalls the whole sweep indefinitely (observed as a SYN-SENT socket to a
# dead host, chunk 1 running 23+ minutes with zero progress).
PER_PROVIDER_BUDGET_S = 120

TERMS_HINTS = re.compile(
    r"(terms|conditions|t&c|tnc|agb|bedingungen|conditions-generales|legals?|"
    r"user-agreement|program-rules|membership-terms|allgemeine)",
    re.I,
)
SIGNUP_HINTS = re.compile(
    r"(join|sign-?up|register|enrol|enroll|anmeld|mitglied-werden|create-account|"
    r"get-started|become-a-member)",
    re.I,
)


def warm_headers(url: str = "https://www.google.com/") -> dict:
    """Browser-like headers. Direct fetches beat a proxy that is out of credit."""
    host = urllib.parse.urlparse(url).netloc
    return {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Referer": "https://www.google.com/",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-User": "?1",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
    }


def _opener() -> urllib.request.OpenerDirector:
    """Build an opener that actually routes HTTPS through the egress proxy.

    urllib's default opener only honours HTTP_PROXY for http:// URLs, so every
    https:// fetch silently went direct — the proxy configured in sweep.sh was never
    used for a single request. Sites that block a datacenter IP then all failed and
    were written off as 'blocked site'. Building the opener explicitly, with
    Basic-auth credentials parsed out of the proxy URL, is what makes HTTPS
    tunnelling work.
    """
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not proxy:
        return urllib.request.build_opener()
    u = urllib.parse.urlparse(proxy)
    handler = urllib.request.ProxyHandler({"https": f"{u.scheme}://{u.hostname}:{u.port}",
                                           "http": f"{u.scheme}://{u.hostname}:{u.port}"})
    opener = urllib.request.build_opener(handler)
    if u.username:
        pw_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        pw_mgr.add_password(None, f"{u.scheme}://{u.hostname}:{u.port}",
                            u.username, urllib.parse.unquote(u.password or ""))
        opener.add_handler(urllib.request.ProxyBasicAuthHandler(pw_mgr))
        opener.add_handler(urllib.request.ProxyDigestAuthHandler(pw_mgr))
    return opener


_OPENER: urllib.request.OpenerDirector | None = None


def http_get(url: str, timeout: int = 45) -> dict:
    """Plain HTTP GET with browser headers. Returns {status, html, error}."""
    import gzip
    import zlib

    req = urllib.request.Request(url, headers=warm_headers(url))
    global _OPENER
    if _OPENER is None:
        _OPENER = _opener()
    # Proxy-Authorization is set per request, not handled by ProxyBasicAuthHandler:
    # the handler only reacts to a 407 challenge and, for CONNECT tunnels, urllib
    # aborts before retrying. Sending the header up front is what actually
    # authenticates the tunnel.
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if proxy:
        pu = urllib.parse.urlparse(proxy)
        if pu.username:
            import base64
            cred = f"{pu.username}:{urllib.parse.unquote(pu.password or '')}".encode()
            req.add_header("Proxy-Authorization", "Basic " + base64.b64encode(cred).decode())
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            raw = r.read()
            enc = (r.headers.get("Content-Encoding") or "").lower()
            # Some servers (southwest.com) send gzip bytes with a misleading or
            # absent Content-Encoding, so trusting the header alone yields 1.7 KB of
            # binary garbage that scores as 1432 "characters" of text and is stored
            # as a successful crawl. Sniff the magic bytes as well.
            if enc == "gzip" or raw[:2] == b"\x1f\x8b":
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            elif enc == "deflate":
                try:
                    raw = zlib.decompress(raw, -zlib.MAX_WBITS)
                except Exception:
                    pass
            charset = "utf-8"
            ct = r.headers.get("Content-Type") or ""
            m = re.search(r"charset=([\w-]+)", ct)
            if m:
                charset = m.group(1)
            return {"status": r.status, "html": raw.decode(charset, "replace")}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "html": "", "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"status": 0, "html": "", "error": str(e)}


def _looks_like_page(html: str, min_text: int = 400) -> bool:
    """True when a fetch produced real readable content.

    Every gate in this crawler used to be `len(html) > 2000`, which passes on
    Akamai deny pages (289 B), "high demand" placeholders (8.9 KB), and 200s
    carrying raw gzip (1.7 KB of mojibake). All three then got stored as successful
    crawls and polluted the corpus. Readability is the honest test; the byte count
    only guards against a 200 that carries nothing at all.
    """
    if not html or len(html) < 400:
        return False
    text = visible_text(html)
    if len(text) < min_text:
        return False
    # Binary junk decodes into runs of replacement/control characters.
    noise = sum(1 for ch in text[:2000] if ch == "\ufffd" or (ord(ch) < 32 and ch not in "\t\n\r"))
    return noise < len(text[:2000]) * 0.1


def fetch(url: str, key: str | None, country: str, timeout: int = 60) -> dict:
    """Fetch a page. Direct first (free); ScrapingBee only when direct is blocked.

    ScrapingBee's 1,000-credit monthly pool runs out fast and its renewal has
    silently lapsed before, so it is a fallback, not the primary path.
    """
    direct = http_get(url, timeout)
    # Accept the direct fetch only when it yields readable content. A byte-count
    # test passes on denial pages, and a 200 carrying binary junk (un-decompressed
    # gzip) also passes it, so both would silently become a "successful" crawl.
    if direct["status"] == 200 and _looks_like_page(direct.get("html", "")):
        direct["via"] = "direct"
        return direct
    if not key:
        # No scraping key configured: report the direct attempt honestly. Labelling
        # a rejected payload "direct" made process() store 1432 chars of binary
        # junk as a successful crawl (southwest.com), and it also stopped the
        # free browserless lane from ever being tried.
        direct["via"] = "direct(blocked)"
        return direct
    sc = scrape(url, key, country, timeout)
    sc["via"] = "scrapingbee"
    if sc["status"] == 200 and len(sc.get("html", "")) > 2000:
        return sc
    direct["via"] = "direct(blocked)"
    return direct



def scrape(url: str, key: str, country: str, timeout: int = 60) -> dict:
    """Fetch a page through ScrapingBee. Returns {status, html, error}."""
    params = {
        "api_key": key,
        "url": url,
        "render_js": "false",
        "premium_proxy": "true",
        "country_code": country,
        "block_resources": "true",
    }
    full = f"{SB_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(full, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return {"status": r.status,
                    "html": r.read().decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        # Drain the body so the connection is reusable, but never let raw bytes
        # become the error string — they end up in D1 and break the SQL literal.
        try:
            e.read()
        except Exception:
            pass
        return {"status": e.code, "html": "", "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"status": 0, "html": "", "error": f"{type(e).__name__}: {e}"[:300]}


def visible_text(html: str, max_chars: int = 20000) -> str:
    html = re.sub(r"<script[^>]*>.*?</script>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<style[^>]*>.*?</style>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", text).strip()[:max_chars]


def cf_direct() -> None:
    """Lift the crawl egress proxy for Cloudflare API calls.

    HTTPS_PROXY is set so page fetches leave via oracle2, but the Cloudflare API
    rejects proxied requests (CONNECT tunnels die with 502). urllib honours
    HTTPS_PROXY automatically, so it must be removed around D1 calls.
    """
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        os.environ.pop(k, None)


def find_links(html: str, base: str, hints: re.Pattern) -> list[str]:
    """Absolute links whose href, data-* attribute, JS config or anchor text match.

    Real sites keep their signup/terms links in three places, so all three are
    scanned: <a href>, framework attributes (data-href, data-url, to=), and
    inline JSON/JS string literals.
    """
    out: list[str] = []

    def add(u: str) -> None:
        u = u.strip().strip("\\\"'")
        if not u or u.startswith(("mailto:", "tel:", "javascript:", "#")):
            return
        absu = urllib.parse.urljoin(base, u)
        if absu.startswith("http") and absu not in out:
            out.append(absu)

    # 1. anchors, by href OR visible text
    for m in re.finditer(r'<a\s[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', html, re.S | re.I):
        href, inner = m.group(1), re.sub(r"<[^>]+>", " ", m.group(2))
        if hints.search(href) or hints.search(inner):
            add(href)

    # 2. framework/bundler attributes
    for m in re.finditer(
        r'(?:data-href|data-url|data-link|href|to|action)\s*=\s*["\']([^"\']{4,200})["\']',
        html, re.I,
    ):
        if hints.search(m.group(1)):
            add(m.group(1))

    # 3. JSON / JS string literals that look like paths or absolute URLs
    for m in re.finditer(r'["\']((?:https?://[^"\'\s]+|/[^"\'\s<>]{3,200}))["\']', html):
        cand = m.group(1)
        if hints.search(cand) and len(cand) < 300:
            add(cand)

    return out


def detect_country(html: str, text: str) -> str | None:
    iso = re.search(r'hreflang=["\']([a-z]{2})-([A-Z]{2})["\']', html)
    if iso:
        return iso.group(2)
    for pat in (r"\bavailable in (?:the )?([A-Z][a-z]+)", r"\bfor residents of (?:the )?([A-Z][a-z]+)"):
        m = re.search(pat, text)
        if m:
            return {"switzerland": "CH", "germany": "DE", "austria": "AT",
                    "united": "US", "canada": "CA", "singapore": "SG"}.get(m.group(1).lower())
    return None


def pick_batch(limit: int, region_filter: str | None) -> list[dict]:
    cf_direct()  # reads too — never through the egress proxy

    where = "WHERE p.program_url IS NOT NULL AND p.program_url <> ''"
    where += " AND (p.next_crawl_at IS NULL OR p.next_crawl_at <= datetime('now'))"
    if region_filter:
        where += f" AND UPPER(COALESCE(p.geo_scope,'GLOBAL')) = {sq(region_filter.upper())}"
    sql = (
        "SELECT p.id, p.company_name, p.program_name, p.program_url, p.sector, "
        "p.region, p.estimated_members, p.country, p.geo_scope "
        f"FROM providers p {where} "
        # Never-crawled first, then the stalest successful crawl, then anything whose
        # backoff has expired. Blocked rows sort last so a healthy queue is not
        # starved by permanently blocked sites.
        "ORDER BY COALESCE(p.crawl_blocked,0) ASC, "
        "p.last_crawled_at IS NOT NULL, p.last_crawled_at ASC, p.id ASC "
        f"LIMIT {int(limit)}"
    )
    return d1(sql)


def process(provider: dict, key: str, dry: bool) -> dict:
    """Crawl one provider: programme page + best signup + best terms link."""
    geo = (provider.get("geo_scope") or "GLOBAL").upper()
    cc = GEO_COUNTRY.get(geo, "us")
    rec = {
        "provider_id": provider["id"],
        "company_name": provider["company_name"],
        "program_name": provider["program_name"],
        "sector": provider.get("sector"),
        "region": provider.get("region"),
        "country": provider.get("country") or "GLOBAL",
        "geo_scope": geo,
        "legal_geo": cc,
        "program_url": provider["program_url"],
        "estimated_members": provider.get("estimated_members"),
    }
    if dry:
        rec.update(crawl_status=0, note="dry-run")
        return rec

    main = fetch(provider["program_url"], key, cc)
    html = main.get("html", "")
    text = visible_text(html)
    rec["crawl_status"] = main.get("status", 0)
    rec["fetch_via"] = main.get("via")
    rec["crawl_error"] = main.get("error")

    # Datacenter IPs get 403'd by ~a third of programme sites. Hand those to the
    # paid residential lane rather than marking them as permanent failures.
    # Also route "200 but no text": a JS-rendered shell returns nothing readable,
    # which hashes to the empty-string digest and is useless to a reviewer. The
    # paid lane renders JS, so it is the only lane that can recover those pages.
    # `garbage` catches a 200 whose body is binary (southwest.com serves gzip bytes
    # under a misleading header): visible_text turns it into 1432 chars of mojibake
    # that passes a length test and would be stored as a successful crawl.
    garbage = rec["crawl_status"] == 200 and not _looks_like_page(html)
    empty_content = rec["crawl_status"] == 200 and len(text.strip()) < 200
    if (rec["crawl_status"] in (403, 429, 503)
            or (rec["crawl_status"] == 0 and html == "")
            or empty_content
            or garbage):
        paid = fetch_paid(provider["program_url"], cc)
        # A 200 with a large body is not success: britishairways returns an 8.9 KB
        # "high demand" placeholder and aeromexico a 6.4 KB Akamai deny page, both
        # of which pass a byte-count gate and would be stored as real crawls.
        # Judge on readable text, and let the caller's own text-length comparison
        # decide whether the escalation actually recovered anything.
        if paid and paid.get("status") == 200 and len(visible_text(paid.get("html", "")).strip()) > 200:
            paid_text = visible_text(paid["html"])
            # Only accept the paid fetch if it actually recovered content.
            if len(paid_text.strip()) > len(text.strip()):
                html = paid["html"]
                text = paid_text
                rec["crawl_status"] = 200
                rec["fetch_via"] = paid.get("lane")
                rec.pop("crawl_error", None)
        elif paid and paid.get("status") == 402:
            rec["paid_lane"] = "out-of-credit"

    rec["html_length"] = len(html)
    rec["text_preview"] = text[:4000]
    rec["crawl_hash"] = hashlib.sha256(text.encode()).hexdigest()[:16]

    signups = find_links(html, provider["program_url"], SIGNUP_HINTS)
    terms = find_links(html, provider["program_url"], TERMS_HINTS)
    rec["signup_url"] = signups[0] if signups else None
    rec["terms_url"] = terms[0] if terms else None
    rec["signup_candidates"] = signups[:5]
    rec["terms_candidates"] = terms[:5]

    # Follow the terms link once: it is where the geographic split shows up.
    if rec["terms_url"]:
        t = fetch(rec["terms_url"], key, cc)
        if t.get("status") == 200:
            ttext = visible_text(t["html"], 8000)
            rec["terms_text"] = ttext[:2500]
            detected = detect_country(t["html"], ttext)
            if detected and detected != rec["country"]:
                rec["country_detected"] = detected

    if not rec.get("country_detected"):
        d = detect_country(html, text)
        if d:
            rec["country_detected"] = d

    rec["crawled_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return rec


def process_with_deadline(provider: dict, key: str | None, dry: bool) -> dict:
    """process() with a hard wall-clock ceiling.

    A thread is used rather than a signal because the hang happens inside a blocking
    socket read, and we want the batch to continue regardless of whether the stuck
    thread can be interrupted. The abandoned thread is a daemon and dies with the
    process; its only cost is one leaked socket for the life of the run, which is a
    far better trade than a stalled sweep.
    """
    box: dict = {}
    done = threading.Event()

    def run():
        try:
            box["rec"] = process(provider, key, dry)
        except Exception as e:
            box["err"] = e
        finally:
            done.set()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    if not done.wait(PER_PROVIDER_BUDGET_S):
        return {
            "provider_id": provider.get("id"),
            "company_name": provider.get("company_name"),
            "program_name": provider.get("program_name"),
            "sector": provider.get("sector"),
            "region": provider.get("region"),
            "program_url": provider.get("program_url"),
            "estimated_members": provider.get("estimated_members"),
            "country": provider.get("country"),
            "geo_scope": provider.get("geo_scope"),
            "crawl_status": 0,
            "crawl_error": f"timeout: no response within {PER_PROVIDER_BUDGET_S}s",
            "fetch_via": "timeout",
            "crawled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    if "err" in box:
        raise box["err"]
    return box["rec"]


def write_d1(records: list[dict], dry: bool) -> None:
    if dry or not records:
        return
    stmts = []
    for r in records:
        # Failures MUST still be written. Skipping status==0 here is what made the
        # sweep loop forever: a provider that fails never gets crawl_attempts
        # incremented or next_crawl_at set, so it keeps sorting to the head of the
        # queue and re-failing every chunk while blocking the real work behind it.
        cols = ["provider_id", "company_name", "program_name", "sector", "region",
                "program_url", "estimated_members", "crawl_status", "crawl_error",
                "html_length", "text_preview", "signup_url", "terms_url", "country",
                "crawl_hash", "crawled_at"]
        vals = [r.get("provider_id"), r.get("company_name"), r.get("program_name"),
                r.get("sector"), r.get("region"), r.get("program_url"),
                r.get("estimated_members"), r.get("crawl_status"), r.get("crawl_error"),
                r.get("html_length"), r.get("text_preview"), r.get("signup_url"),
                r.get("terms_url"), r.get("country"), r.get("crawl_hash"), r.get("crawled_at")]
        stmts.append(
            f"INSERT INTO crawled_data ({', '.join(cols)}) VALUES ({', '.join(sq(v) for v in vals)});"
        )
        status = r.get("crawl_status") or 0
        stamp = sq(r.get("crawled_at"))
        if status == 200:
            # Success: schedule the normal rolling revisit. next_crawl_at MUST be set
            # forward — leaving it NULL means 'due now', so every success re-entered
            # the queue immediately and the sweep re-crawled the same rows instead of
            # moving on. NULL is the catch-up signal, not 'done'.
            stmts.append(
                f"UPDATE providers SET last_crawled_at = {stamp}, "
                f"crawl_hash = {sq(r.get('crawl_hash'))}, "
                f"crawl_attempts = COALESCE(crawl_attempts,0) + 1, "
                f"crawl_blocked = 0, crawl_blocked_status = NULL, "
                f"next_crawl_at = datetime({stamp}, '+{CRAWLED_REVISIT_DAYS} days'), "
                f"signup_url = COALESCE({sq(r.get('signup_url'))}, signup_url), "
                f"terms_url = COALESCE({sq(r.get('terms_url'))}, terms_url) "
                f"WHERE id = {int(r['provider_id'])};"
            )
        else:
            # Blocked: back off to the slow lane instead of burning daily slots.
            stmts.append(
                f"UPDATE providers SET crawl_attempts = COALESCE(crawl_attempts,0) + 1, "
                f"crawl_blocked = 1, crawl_blocked_status = {status}, "
                f"crawl_blocked_at = {stamp}, "
                f"next_crawl_at = datetime({stamp}, '+{BLOCKED_RETRY_DAYS} days') "
                f"WHERE id = {int(r['provider_id'])};"
            )
    for i, s in enumerate(stmts, 1):
        cf_direct()  # D1 writes must not go through the crawl egress proxy
        d1(s)
        if i % 20 == 0:
            print(f"  d1 write {i}/{len(stmts)}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--region", help="only this geo_scope, e.g. EEA / US / CH")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--egress", help="proxy URL for ScrapingBee calls (e.g. http://127.0.0.1:8888)")
    args = ap.parse_args()

    if args.egress:
        os.environ["HTTPS_PROXY"] = args.egress
        os.environ["HTTP_PROXY"] = args.egress
        print(f"egress via {args.egress}")

    batch = pick_batch(args.limit, args.region)
    print(f"rolling batch: {len(batch)} provider(s)")
    if not batch:
        print("nothing to crawl (all providers recently crawled)")
        return 0

    key = os.environ.get("SCRAPINGBEE_API_KEY") if not args.dry_run else None
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    records: list[dict] = []

    for i, p in enumerate(batch, 1):
        print(f"[{i}/{len(batch)}] {p['company_name']} / {p['program_name']} ({p.get('geo_scope')})")
        rec = process_with_deadline(p, key, args.dry_run)
        records.append(rec)
        print(f"   status={rec.get('crawl_status')} via={rec.get('fetch_via')} signup={'y' if rec.get('signup_url') else 'n'} "
              f"terms={'y' if rec.get('terms_url') else 'n'} country={rec.get('country_detected') or rec.get('country')}")
        if not args.dry_run and i < len(batch):
            # CRAWL_DELAY lets the catch-up sweep run slower than the daily timer.
            time.sleep(float(os.environ.get("CRAWL_DELAY", "1.2")))


    out_file = OUT / f"crawl_{stamp}.json"
    out_file.write_text(json.dumps(records, indent=2))
    print(f"wrote {out_file} ({len(records)} records)")

    ok = sum(1 for r in records if r.get("crawl_status") == 200)
    with_signup = sum(1 for r in records if r.get("signup_url"))
    with_terms = sum(1 for r in records if r.get("terms_url"))
    print(f"ok={ok}/{len(records)} signup_url={with_signup} terms_url={with_terms}")

    write_d1(records, args.dry_run)
    if args.dry_run:
        print("dry-run: D1 untouched")
    else:
        # Verify rather than assert. The old code printed "D1 updated" no matter
        # what, which hid a total write failure for an entire sweep.
        touched = [r for r in records if r.get("provider_id")]
        if not touched:
            print("D1: nothing to write")
        else:
            ids = ",".join(str(int(r["provider_id"])) for r in touched)
            try:
                back = d1(f"SELECT COUNT(*) AS c FROM providers WHERE id IN ({ids}) "
                          f"AND crawl_attempts > 0 AND crawl_blocked_at IS NOT NULL")
                n = back[0]["c"] if back else 0
                print(f"D1 updated: {n}/{len(touched)} provider row(s) stamped")
            except Exception as e:
                print(f"D1 write could not be verified: {type(e).__name__}: {str(e)[:120]}")

    # Dual-write: mirror into Neon staging as review suggestions. This runs AFTER
    # the D1 write and can never fail the crawl — a lost suggestion is acceptable,
    # a lost crawl is not. staging is INSERT-only for this role by design.
    if not args.dry_run:
        try:
            from stage_neon import stage as stage_obs
            ins, skip = stage_obs(records, run_id=stamp)
            print(f"staged to Neon: inserted={ins} skipped={skip}")
        except Exception as e:
            print(f"staging skipped ({type(e).__name__}: {str(e)[:90]})")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
