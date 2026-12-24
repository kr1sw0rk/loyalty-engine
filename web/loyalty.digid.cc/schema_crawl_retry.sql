-- Low-frequency retry lane for crawl-blocked providers.
-- Applied with: python3 scripts/apply_migration.py web/loyalty.digid.cc/schema_crawl_retry.sql
--
-- WHY: datacenter IPs get 403'd by roughly a third of loyalty-programme sites. Those
-- providers should not be re-crawled daily at full cost, and they should not be
-- silently counted as "crawled". They get their own slower cadence (default 14 days)
-- and an explicit blocked state, so a later run with residential IPs can clear them.

ALTER TABLE providers ADD COLUMN crawl_blocked INTEGER DEFAULT 0;
ALTER TABLE providers ADD COLUMN crawl_blocked_status INTEGER;
ALTER TABLE providers ADD COLUMN crawl_blocked_at TEXT;
ALTER TABLE providers ADD COLUMN crawl_attempts INTEGER DEFAULT 0;
ALTER TABLE providers ADD COLUMN next_crawl_at TEXT;

CREATE INDEX IF NOT EXISTS idx_providers_next_crawl ON providers(next_crawl_at);
CREATE INDEX IF NOT EXISTS idx_providers_blocked ON providers(crawl_blocked);
