# Deploying Loyalty Engine

Two independent deployables live in the `DigidPay` Cloudflare account
`2d49fef2c03a441eb1503823f72989af`:

| Cloudflare name | Type | Public URL | Source |
|---|---|---|---|
| `loyalty-digid` | Pages project | `loyalty.digid.cc` | `web/loyalty.digid.cc/` |
| `loyalty-engine-api` | Worker (legacy) | `api.loyalty.digid.cc` | superseded by the Pages `_worker.js` |

The site is **not** in the `Kriswork` (`757c0131…`) or `Marker DAO` (`8cd5fda5…`)
accounts. A token for those accounts cannot deploy this.

## Credential

1Password vault **`digid pay`**, item **`digid.cc API Token`**
(`w5ivwnm42m3vqw4pc4ya3qw5vm`, prefix `cfut_…`).

```bash
export CLOUDFLARE_API_TOKEN=$(op item get w5ivwnm42m3vqw4pc4ya3qw5vm --vault "digid pay" --fields credential --reveal)
export CLOUDFLARE_ACCOUNT_ID=2d49fef2c03a441eb1503823f72989af
```

## Deploy the site (Pages)

```bash
cd web/loyalty.digid.cc && wrangler pages deploy . --project-name loyalty-digid --branch main --commit-dirty=true
```

Verify: `curl -sS https://loyalty.digid.cc/api/stats` and compare
`shasum -a 256 <(curl -sS https://loyalty.digid.cc/js/app.js)` against the local file.

Rollback: re-promote the previous deployment in the Pages dashboard, or
`git revert <commit>` and redeploy.

`pages_build_output_dir = "."` is required in `wrangler.toml` — without it Pages
ignores the whole config file (including the D1 binding).

## Deploy the legacy API Worker

Only if you still need `api.loyalty.digid.cc`:

```bash
cd web/loyalty.digid.cc && wrangler deploy src/worker.js --name loyalty-engine-api
```

## D1 dataset

D1 database `loyalty-engine` (`47b61c88-e0f5-4a82-ad1d-c80dbd727ef5`) is the
single source of truth for the online interface. The site reads it through
`_worker.js` (`/api/providers`, `/api/parameters`, `/api/normalized`,
`/api/stats`). `data/loyalty_*.json` are only a degraded fallback.

Sync the corpus into D1 (idempotent — safe to re-run):

```bash
export CLOUDFLARE_API_TOKEN=$(op item get w5ivwnm42m3vqw4pc4ya3qw5vm --vault "digid pay" --fields credential --reveal)
python3 scripts/sync_d1.py --dry-run     # preview
python3 scripts/sync_d1.py              # upsert + refresh fallback JSON
python3 scripts/sync_d1.py --replace    # also overwrite existing provider rows
```

`sync_d1.py` dedupes on `(company_name, program_name)` in Python before writing,
because the `providers` table has **no UNIQUE index** on that pair — `INSERT OR
REPLACE` appends instead of replacing. Re-runs are no-ops (`already in D1: N,
new: 0`), and the script prints the duplicate-group count after writing.

Crawler output that should feed this loop: `crawler/crawl.py` (ScrapingBee fetch)
→ `crawler/analyze.py` (LLM extraction) → JSON → `sync_d1.py --providers <file>`.
The crawler currently writes to `web/loyalty.digid.cc/data/crawled/` and is run
manually; it has no scheduler yet.
