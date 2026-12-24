-- Normalise geographic labels in the loyalty dataset.
-- Applied with: python3 scripts/apply_migration.py web/loyalty.digid.cc/schema_geo_normalize.sql
--
-- Problems found 2026-12-24:
--   * region is NULL for 658 of 953 providers  -> they were silently classed GLOBAL
--   * region 'middle_efrica' is a typo for middle_east_africa
--   * geo_scope was derived as UPPER(region), leaking raw region names instead of a
--     stable enum, so "GLOBAL" mixed real global programmes with unknowns
--   * a programme offered per-country must be one row per country; GLOBAL means
--     genuinely cross-border, UNKNOWN means not yet determined

-- 1. Repair the typo
UPDATE providers SET region = 'middle_east_africa' WHERE region = 'middle_efrica';

-- 2. Stable geo_scope enum
UPDATE providers SET geo_scope = 'NORTH_AMERICA' WHERE LOWER(COALESCE(region,'')) IN ('north_america','us','canada');
UPDATE providers SET geo_scope = 'LATIN_AMERICA' WHERE LOWER(COALESCE(region,'')) = 'latin_america';
UPDATE providers SET geo_scope = 'EUROPE'        WHERE LOWER(COALESCE(region,'')) IN ('europe','eea','uk','ch','switzerland');
UPDATE providers SET geo_scope = 'ASIA_PACIFIC'  WHERE LOWER(COALESCE(region,'')) = 'asia_pacific';
UPDATE providers SET geo_scope = 'MIDDLE_EAST_AFRICA' WHERE LOWER(COALESCE(region,'')) = 'middle_east_africa';
UPDATE providers SET geo_scope = 'GLOBAL'        WHERE LOWER(COALESCE(region,'')) = 'global';

-- 3. Anything still unknown is UNKNOWN, never GLOBAL. A programme whose geography
--    nobody has established is not a worldwide programme.
UPDATE providers SET geo_scope = 'UNKNOWN' WHERE geo_scope IS NULL OR geo_scope = '' OR geo_scope NOT IN
    ('NORTH_AMERICA','LATIN_AMERICA','EUROPE','ASIA_PACIFIC','MIDDLE_EAST_AFRICA','GLOBAL','UNKNOWN');

-- 4. country: GLOBAL only stays GLOBAL when the programme really is cross-border.
--    Everything unknown becomes 'ZZ' (user-assigned "not determined") so a later
--    crawl pass can find and fill it instead of it masquerading as global.
UPDATE providers SET country = 'ZZ' WHERE country IS NULL OR country = '';
UPDATE providers SET country = 'ZZ' WHERE country = 'GLOBAL' AND COALESCE(region,'') NOT IN ('global','GLOBAL');

-- Hand the genuinely global rows an explicit 'GLOBAL' country.
UPDATE providers SET country = 'GLOBAL' WHERE geo_scope = 'GLOBAL' AND country = 'ZZ';

CREATE INDEX IF NOT EXISTS idx_providers_country_scope ON providers(country, geo_scope);
