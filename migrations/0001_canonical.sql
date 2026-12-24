-- Loyalty Engine — canonical data store (Neon Postgres)
-- ============================================================================
-- Design: docs/canonical-data-architecture.md
--
-- The safety guarantee is a GRANT, not a convention: the crawler's role holds
-- INSERT on staging and nothing else, so a buggy crawler cannot overwrite
-- confirmed data. That is enforced at the bottom of this file.
--
-- Apply:  python3 scripts/apply_neon.py migrations/0001_canonical.sql
-- Idempotent: every CREATE is IF NOT EXISTS; grants are re-runnable.

CREATE SCHEMA IF NOT EXISTS staging;
CREATE SCHEMA IF NOT EXISTS canonical;

-- ---------------------------------------------------------------------------
-- STAGING — crawler writes here, append-only suggestions
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS staging.observation (
    id             bigserial PRIMARY KEY,
    provider_key   text NOT NULL,
    observed_at    timestamptz NOT NULL DEFAULT now(),
    source         text NOT NULL DEFAULT 'direct',   -- direct | evomi-scraper | evomi-proxy | llm
    http_status    int,
    content_hash   text,
    payload        jsonb NOT NULL DEFAULT '{}'::jsonb,
    crawl_run_id   text,
    -- One row per (provider, content): an unchanged page must not re-enter review
    -- on every sweep. content_hash NULL means "unparseable page" — always queued.
    CONSTRAINT observation_uniq UNIQUE (provider_key, content_hash)
);
CREATE INDEX IF NOT EXISTS idx_obs_provider ON staging.observation (provider_key);
-- Partial indexes cannot contain a subquery, so "unreviewed" is not an index
-- predicate. The review lookup is driven from canonical.review instead, which
-- already has a unique index on observation_id.
DROP INDEX IF EXISTS staging.idx_obs_unreviewed;
CREATE INDEX IF NOT EXISTS idx_obs_run ON staging.observation (crawl_run_id);

-- ---------------------------------------------------------------------------
-- CANONICAL — only the publisher writes here
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS canonical.provider (
    provider_key       text PRIMARY KEY,
    company_name       text NOT NULL,
    program_name       text NOT NULL,
    sector             text,
    geo_scope          text,
    country            text,
    program_url        text,
    signup_url         text,
    terms_url          text,
    estimated_members  bigint,
    -- provenance of estimated_members: 'published' (programme states it) vs
    -- 'llm' (inferred) vs NULL (unknown). A benchmark's credibility depends on
    -- never blurring these.
    members_source     text CHECK (members_source IN ('published','llm','estimate')),
    tiers              jsonb,
    earn_rate          text,
    status             text NOT NULL DEFAULT 'confirmed'
                       CHECK (status IN ('confirmed','retired')),
    created_at         timestamptz NOT NULL DEFAULT now(),
    first_confirmed_at timestamptz NOT NULL DEFAULT now(),
    last_confirmed_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_provider_status ON canonical.provider (status);
CREATE INDEX IF NOT EXISTS idx_provider_geo ON canonical.provider (geo_scope);

-- Append-only field history. Never UPDATEd: this is the only answer to
-- "when did this URL change and who approved it".
CREATE TABLE IF NOT EXISTS canonical.provider_history (
    id             bigserial PRIMARY KEY,
    provider_key   text NOT NULL REFERENCES canonical.provider(provider_key),
    field          text NOT NULL,
    old_value      text,
    new_value      text,
    changed_at     timestamptz NOT NULL DEFAULT now(),
    approved_by    text NOT NULL,
    observation_id bigint REFERENCES staging.observation(id),
    note           text
);
CREATE INDEX IF NOT EXISTS idx_hist_provider ON canonical.provider_history (provider_key, changed_at DESC);

-- Review audit: one decision per observation.
CREATE TABLE IF NOT EXISTS canonical.review (
    id             bigserial PRIMARY KEY,
    observation_id bigint NOT NULL REFERENCES staging.observation(id),
    decision       text NOT NULL CHECK (decision IN ('approved','rejected','superseded')),
    decided_by     text NOT NULL,
    decided_at     timestamptz NOT NULL DEFAULT now(),
    fields_applied jsonb,
    note           text,
    CONSTRAINT review_one_per_obs UNIQUE (observation_id)
);

-- Publish ledger: what the serving mirror is currently showing.
CREATE TABLE IF NOT EXISTS canonical.publish_state (
    id           int PRIMARY KEY DEFAULT 1,
    snapshot_id  text,
    published_at timestamptz,
    row_count    int,
    CONSTRAINT publish_state_single CHECK (id = 1)
);
INSERT INTO canonical.publish_state (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

-- ---------------------------------------------------------------------------
-- PRIVILEGE SEPARATION — the actual guarantee
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'loyalty_crawler') THEN
        CREATE ROLE loyalty_crawler LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'loyalty_publisher') THEN
        CREATE ROLE loyalty_publisher LOGIN;
    END IF;
END $$;

REVOKE ALL ON SCHEMA canonical FROM loyalty_crawler;
GRANT USAGE ON SCHEMA staging TO loyalty_crawler;
GRANT INSERT ON ALL TABLES IN SCHEMA staging TO loyalty_crawler;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA staging TO loyalty_crawler;
GRANT SELECT ON staging.observation TO loyalty_crawler;

GRANT USAGE ON SCHEMA canonical, staging TO loyalty_publisher;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA canonical TO loyalty_publisher;
GRANT SELECT, UPDATE ON staging.observation TO loyalty_publisher;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA canonical TO loyalty_publisher;
