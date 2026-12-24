-- Loyalty Engine: geographic targeting + capture URLs for the live D1 database.
-- Apply with: python3 scripts/apply_migration.py
--
-- WHY: loyalty programmes are routinely offered per-country with DIFFERENT signup
-- flows, terms documents and earning rules under the same programme brand. A single
-- (company_name, program_name) row cannot represent "Amex Membership Rewards (CH)"
-- vs "(US)". This adds a per-country dimension plus the two URLs needed before any
-- signup integration can exist.

-- ---------------------------------------------------------------- providers
ALTER TABLE providers ADD COLUMN signup_url TEXT;
ALTER TABLE providers ADD COLUMN terms_url TEXT;
-- ISO 3166-1 alpha-2 ('CH', 'US', 'GB') or 'GLOBAL' when the programme is not
-- country-specific. Multi-country programmes get one row per country.
ALTER TABLE providers ADD COLUMN country TEXT;
-- Region as the crawler/geo logic understands it: EEA, CH, UK, US, CA, APAC, LATAM, MEA, GLOBAL.
ALTER TABLE providers ADD COLUMN geo_scope TEXT;
-- Which row is the canonical programme, when several country rows exist.
ALTER TABLE providers ADD COLUMN is_canonical INTEGER DEFAULT 1;
-- The regional variant this row belongs to (NULL for the canonical row).
ALTER TABLE providers ADD COLUMN variant_of INTEGER REFERENCES providers(id);
ALTER TABLE providers ADD COLUMN last_crawled_at TEXT;
ALTER TABLE providers ADD COLUMN crawl_hash TEXT;

-- Identity is (company, program, country): "Amex MR / US" and "Amex MR / CH" are
-- two programmes with two signup flows, not one row.
UPDATE providers SET country = 'GLOBAL' WHERE country IS NULL;
UPDATE providers SET geo_scope = UPPER(COALESCE(region, 'GLOBAL')) WHERE geo_scope IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS ux_providers_identity
    ON providers(company_name, program_name, country);
CREATE INDEX IF NOT EXISTS idx_providers_country ON providers(country);
CREATE INDEX IF NOT EXISTS idx_providers_geo_scope ON providers(geo_scope);
CREATE INDEX IF NOT EXISTS idx_providers_canonical ON providers(is_canonical);

-- ------------------------------------------------------------ crawled_data
ALTER TABLE crawled_data ADD COLUMN signup_url TEXT;
ALTER TABLE crawled_data ADD COLUMN terms_url TEXT;
ALTER TABLE crawled_data ADD COLUMN country TEXT;
ALTER TABLE crawled_data ADD COLUMN crawl_hash TEXT;

CREATE INDEX IF NOT EXISTS idx_crawled_company ON crawled_data(company_name, program_name);
CREATE INDEX IF NOT EXISTS idx_crawled_at ON crawled_data(crawled_at);

-- --------------------------------------------------- normalized_records_full
ALTER TABLE normalized_records_full ADD COLUMN signup_url TEXT;
ALTER TABLE normalized_records_full ADD COLUMN terms_url TEXT;
ALTER TABLE normalized_records_full ADD COLUMN country TEXT;
ALTER TABLE normalized_records_full ADD COLUMN geo_scope TEXT;
ALTER TABLE normalized_records_full ADD COLUMN provider_id INTEGER REFERENCES providers(id);
