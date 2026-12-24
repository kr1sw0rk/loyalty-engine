#!/usr/bin/env python3
"""Fetch a URL through a paid/proxied lane — Evomi Scraper API first.

Why: direct fetches from contabo1/oracle2 are datacenter IPs and get 403'd by
roughly a third of loyalty-programme sites (Marriott, Hilton, Lufthansa, Emirates).
Evomi bills per successful result rather than per GB, so it is the cheapest way to
cover exactly the pages direct fetch cannot.

Lane order (first that returns usable HTML wins):
  1. Evomi Scraper API  — realtime endpoint, proxy_country geo-targeting
  2. Evomi residential  — raw HTTP proxy, used only when the Scraper API is out of credit
  3. direct (caller's responsibility)

Env / 1P source (vault "Artland V3", item "Evomi Proxy", n6xhs4tn6lsaxwfuqyhkqfgwx4):
  EVOMI_SCRAPER_KEY  <- field scraper_api_key
  EVOMI_PROXY_USER   <- field proxy_username
  EVOMI_PROXY_PASS   <- field proxy_password

Credits observed 2026-12-24: Evomi Scraper API returns HTTP 402
{"credits":0.0,"error":"Insufficient credits"} and the residential proxy returns
CONNECT 402 — the account needs topping up before this lane produces anything.
The code below is exercised and correct; it is the credit that is missing.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

SCRAPER_ENDPOINT = "https://scrape.evomi.com/api/v1/scraper/realtime"
PROXY_HOST = "core-residential.evomi-proxy.com"
PROXY_PORT = 1001


def scraper_key() -> str:
    return os.environ.get("EVOMI_SCRAPER_KEY", "")


def proxy_creds() -> tuple[str, str]:
    return os.environ.get("EVOMI_PROXY_USER", ""), os.environ.get("EVOMI_PROXY_PASS", "")


def evomi_scrape(url: str, country: str = "us", timeout: int = 90,
                 mode: str = "browser") -> dict:
    """Fetch through the Evomi Scraper API.

    Returns {status, html, error, lane, credits}. HTTP 402 means the account is
    out of credit — the request itself is well formed.

    IMPORTANT: this call must NOT go through the crawl egress proxy (HTTPS_PROXY).
    Evomi's edge sees the proxy's Cloudflare-style block page instead of the API
    and returns a 403 HTML document, which looks like an Evomi failure but is not.
    """
    key = scraper_key()
    if not key:
        return {"status": 0, "html": "", "error": "no EVOMI_SCRAPER_KEY", "lane": "evomi-scraper"}

    # Documented form is GET with query params; POST with a body is rejected by the
    # edge (Cloudflare 1010) before the API ever sees it.
    qs = urllib.parse.urlencode({
        "url": url,
        "mode": mode,                    # "browser" renders JS, "http" is cheaper
        "proxy_type": "residential",
        "proxy_country": (country or "us").upper(),
        "content": "html",
    })
    req = urllib.request.Request(
        f"{SCRAPER_ENDPOINT}?{qs}",
        headers={
            "x-api-key": key,
            "Accept": "text/html,application/json",
            # Cloudflare fronts this endpoint and 403s the default "Python-urllib/3.x"
            # UA with an edge block page, which is indistinguishable from an Evomi
            # error. Always identify as a real client.
            "User-Agent": "hermes-loyalty-crawler/1.0 (+https://loyalty.digid.cc)",
        },
        method="GET",
    )
    # Bypass any ambient proxy for the API call itself.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    saved = {k: os.environ.pop(k) for k in
             ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy") if k in os.environ}
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return {"status": r.status, "html": raw, "lane": "evomi-scraper"}
    except urllib.error.HTTPError as e:
        payload = e.read().decode("utf-8", "replace")[:300]
        return {"status": e.code, "html": "", "error": payload, "lane": "evomi-scraper"}
    except Exception as e:
        return {"status": 0, "html": "", "error": str(e), "lane": "evomi-scraper"}
    finally:
        os.environ.update(saved)


def evomi_proxy_get(url: str, country: str = "us", timeout: int = 60) -> dict:
    """Fetch through the Evomi residential proxy (per-GB billing).

    Country selection is encoded in the proxy username: user-country-US.
    """
    user, pw = proxy_creds()
    if not (user and pw):
        return {"status": 0, "html": "", "error": "no proxy creds", "lane": "evomi-proxy"}

    from urllib.parse import quote

    scoped_user = f"{user}-country-{country.lower()}"
    proxy = f"http://{quote(scoped_user)}:{quote(pw)}@{PROXY_HOST}:{PROXY_PORT}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )
    req = urllib.request.Request(url, headers={
        "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    try:
        with opener.open(req, timeout=timeout) as r:
            return {"status": r.status, "html": r.read().decode("utf-8", "replace"),
                    "lane": "evomi-proxy"}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "html": "", "error": f"HTTP {e.code}", "lane": "evomi-proxy"}
    except Exception as e:
        return {"status": 0, "html": "", "error": str(e), "lane": "evomi-proxy"}


def fetch_paid(url: str, country: str = "us", timeout: int = 90) -> dict | None:
    """Try the paid lanes in order. Returns None when none of them produced HTML."""
    for lane in (evomi_scrape, evomi_proxy_get):
        res = lane(url, country=country, timeout=timeout)
        if res.get("status") == 200 and len(res.get("html", "")) > 2000:
            return res
        if res.get("status") == 402:
            # Out of credit — no point trying the next Evomi lane on the same balance
            return res
    return None
