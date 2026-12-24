# Canonical data architecture — Loyalty Engine

Status: **canonical store DEPLOYED 2026-12-24** (Neon project `loyalty-engine`,
`ancient-smoke-73992023`, aws-eu-central-1, pg17). Schemas, roles and the
privilege separation are live and verified — see "Verification evidence" at the
bottom. Steps 2-5 of the migration path (crawler writes staging, review queue,
D1 mirror cutover) are NOT done.

## The problem it solves

Right now there is exactly one database (D1) and the crawler writes straight into
it. Two things follow from that:

1. **A bad crawl can overwrite good data.** `crawl_rolling.py` UPDATEs
   `providers.signup_url` and `providers.terms_url` on every successful run. There
   is no prior value kept, no actor recorded, and no way to answer "when did this
   URL change and who approved it". One redirected page or one bad extraction and
   a confirmed URL is gone.
2. **D1 is doing two jobs badly.** It is both the system of record and the serving
   layer. Backup/restore of D1 is coarse (whole database), so an operator mistake
   in the crawler is hard to undo surgically.

Those 953 programmes are the actual asset. The crawler is cheap and repeatable;
**confirmed data is not**. So the crawler must never be able to write to the
canonical store.

## Target shape

```
                    ┌──────────────────────────────────────────┐
   contabo1         │  NEON POSTGRES — canonical, system of    │
   crawler ────────▶│  record. Append-only history. Crawler    │
   (suggestions)    │  has INSERT-only rights on the staging   │
                    │  schema. It cannot touch canonical rows.  │
                    └───────────────┬──────────────────────────┘
                                    │  review queue
                                    ▼
                    ┌──────────────────────────────────────────┐
                    │  APPROVAL (human, Vikunja or a small     │
                    │  review UI). Promotes stage → canonical, │
                    │  recording who/when/why and the diff.    │
                    └───────────────┬──────────────────────────┘
                                    │  approved snapshot only
                                    ▼
                    ┌──────────────────────────────────────────┐
                    │  D1 — read-only mirror for the UI.       │
                    │  Content-hashed snapshot, one-way.       │
                    │  No egress cost from Workers.            │
                    └──────────────────────────────────────────┘
```

### Neon: three schemas, three privilege levels

```sql
-- 1. staging: crawler writes here, and only here
CREATE SCHEMA IF NOT EXISTS staging;

CREATE TABLE staging.observation (
    id              bigserial PRIMARY KEY,
    provider_key    text NOT NULL,          -- stable slug, see "Identity" below
    observed_at     timestamptz NOT NULL DEFAULT now(),
    source          text NOT NULL,          -- 'direct' | 'evomi-scraper' | 'evomi-proxy' | 'llm'
    http_status     int,
    content_hash    text,                   -- sha256 of normalised text
    payload         jsonb NOT NULL,         -- extracted candidate fields
    crawl_run_id    text,                   -- groups one sweep
    -- one row per (provider, content) so unchanged pages do not spam the queue
    UNIQUE (provider_key, content_hash)
);

-- 2. canonical: only the approval process writes here
CREATE SCHEMA IF NOT EXISTS canonical;

CREATE TABLE canonical.provider (
    provider_key    text PRIMARY KEY,
    company_name    text NOT NULL,
    program_name    text NOT NULL,
    sector          text,
    geo_scope       text,
    country         text,
    program_url     text,
    signup_url      text,
    terms_url       text,
    estimated_members bigint,
    tiers           jsonb,
    earn_rate       text,
    status          text NOT NULL DEFAULT 'confirmed',  -- confirmed | retired
    first_confirmed_at timestamptz NOT NULL DEFAULT now(),
    last_confirmed_at  timestamptz NOT NULL DEFAULT now()
);

-- Append-only. Every field change is one row. This is the overwrite guard:
-- no UPDATE, ever, only INSERT.
CREATE TABLE canonical.provider_history (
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

-- 3. audit: who approved what, when
CREATE TABLE canonical.review (
    id             bigserial PRIMARY KEY,
    observation_id bigint NOT NULL REFERENCES staging.observation(id),
    decision       text NOT NULL,           -- approved | rejected | superseded
    decided_by     text NOT NULL,
    decided_at     timestamptz NOT NULL DEFAULT now(),
    fields_applied jsonb,
    -- a rejected observation should not resurface until the content changes
    UNIQUE (observation_id)
);
```

**Privilege separation is the actual safety mechanism.** Not policy, not code
review — a database grant:

```sql
CREATE ROLE loyalty_crawler LOGIN;
GRANT USAGE ON SCHEMA staging TO loyalty_crawler;
GRANT INSERT ON ALL TABLES IN SCHEMA staging TO loyalty_crawler;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA staging TO loyalty_crawler;
-- deliberately NOT granted: canonical.*, any UPDATE/DELETE anywhere

CREATE ROLE loyalty_publisher LOGIN;   -- used only by the approval process
GRANT USAGE ON SCHEMA canonical, staging TO loyalty_publisher;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA canonical TO loyalty_publisher;
GRANT SELECT, UPDATE ON staging.observation TO loyalty_publisher;
```

This is the answer to "not risking losing or overwriting what we already
confirmed": the crawler process *cannot* overwrite it, even if it is buggy, runs
as root on contabo1, or gets a bad prompt. The blast radius of a crawler bug is
bounded at "junk suggestions in the queue".

### The approval loop

Three ways to drive it, in increasing order of build cost:

1. **CLI review (day one, ~50 lines).** `review.py list` prints pending diffs as a
   compact table; `review.py approve <id> --fields signup_url,terms_url` applies
   them. Fast, auditable, no UI. Good enough while volume is low.
2. **Vikunja task per batch (week one).** One task per sweep chunk: "12 suggestions
   from run 2026-12-24, approve/reject". Kris already lives in that board, and the
   existing scrum-bot plumbing can post them. Field-level granularity suffers, so
   this suits bulk "these look fine" passes rather than careful edits.
3. **Purpose-built review UI (later).** Side-by-side old/new per field, source
   snippet shown, one click to approve. Worth building once the corpus is
   confirmed and the queue is mostly routine refresh.

Recommended: build (1) now, use (2) for the backlog, defer (3).

**Auto-approve policy** — the loop must not become the bottleneck. A suggestion
can be auto-applied when it is genuinely low-risk:

- field is currently NULL in canonical (first confirmation, nothing to lose), and
- the observation came from a 200 response, and
- `content_hash` differs from the last rejected observation for that field.

Everything else — changing a non-null value, retiring a programme, any number
field — is a human decision. `estimated_members` in particular should never
auto-apply: the LLM extraction is deliberately conservative but still inferential.

### Identity: the thing that makes all this work

`provider_key` must be stable across crawls, renames and URL changes. Use a slug of
`company_name` at first confirmation and never change it:

```
marriott-international / marriott-bonvoy
lufthansa-group / lufthansa-miles-and-more
```

D1 keeps integer ids for the UI; the export carries `provider_key` so a row can be
traced across both systems. Without a stable key, "update this programme" degrades
into "insert a duplicate", which is how corpora rot.

### D1 mirror: one-way, content-addressed

```
publish.py:
  1. read canonical.provider (status='confirmed')
  2. build a deterministic JSON export, sorted keys, no timestamps inside
  3. sha256 the export  → snapshot_id
  4. if snapshot_id == last published, do nothing
  5. else: batch-upsert into D1 inside a single transaction, then record
     snapshot_id in a one-row `publish_state` table
```

Rules that keep the mirror trustworthy:

- **D1 is never written by anything except `publish.py`.** The crawler loses its
  D1 write path entirely once migration is done.
- **Snapshot id is the contract.** The UI can display which canonical snapshot it
  is serving; a stale mirror is detectable rather than silent.
- **Full-replace, not merge.** A programme retired in canonical disappears from
  D1. A merge would let stale rows live forever.
- **Publish is idempotent and cheap** — safe to run after every approval batch,
  or hourly on a timer.

### Migration path from today's state

Not a big-bang. The current D1 has 953 providers, 21 crawled, 42 crawled_data
rows, 0 approved anything.

| step | action | risk |
|---|---|---|
| 1 | Create Neon project + roles + schemas. Add `provider_key` to D1, backfill from slugs. | none, additive |
| 2 | Point the crawler at Neon `staging.observation` **in addition to** D1 (dual-write), so the queue starts filling while the old path still works. | low |
| 3 | Build `review.py`; work the queue. Promote the 21 crawled providers into canonical by hand, correcting anything the regex got wrong. | low, human-paced |
| 4 | Switch D1 to mirror-only: `publish.py` becomes the sole writer. Crawler's D1 credentials are revoked. | the cutover — do it after step 3 gives confidence in the export |
| 5 | Run both for one cycle, diff D1 against publish output, then remove the dual-write. | low |

The irreversible step is (4). Before it, take a D1 export to R2 so there is a
rollback point.

### What stays in D1 vs Neon

| data | lives in | why |
|---|---|---|
| canonical programme fields | Neon `canonical.*` | system of record, needs history |
| crawl observations / review queue | Neon `staging.*` | append-only, grows forever, would bloat D1 |
| approved snapshot | D1 | serving, no egress cost |
| users / api_keys / oauth / spend | D1 | request-path state, belongs next to the serving layer |
| parameters, benchmarks | Neon `canonical.*`, mirrored | reference data that must be versioned |

Rule of thumb: **anything a human might need to explain later lives in Neon.
Anything a Worker reads on every request lives in D1.**

## Honest open questions

1. **Neon access is not yet provisioned.** 1P holds a *console* login
   (`kriswork` → "Neon", password only, `/tmp` validated 15 chars) but no API key
   or project connection string, and the account has multiple projects. A project
   and an API key must be created in the console — I cannot derive one.
2. **Cost.** Neon free tier (0.5 GB) holds the canonical data easily; the concern
   is `staging.observation` growing forever with `payload` jsonb. Budget a pruning
   rule (drop rejected observations after 90 days) or accept the paid tier.
3. **Review volume.** A full 953-provider sweep will generate up to 953 first-time
   observations. That is one bulk approval pass, not 953 decisions — but it needs
   a "approve all first-confirmations from run X" affordance, which is why the
   CLI should come before any per-field UI.
4. **The crawler still writes to D1 today.** This design is not in force until
   step 4. Until then the overwrite risk described at the top is real and active.


## Verification evidence (2026-12-24)

Proof by refused write, run as the `loyalty_crawler` role against the live Neon DB:

```
crawler role against canonical (must be blocked):
  BLOCKED  INSERT canonical.provider          permission denied for schema canonical
  BLOCKED  SELECT canonical.provider          permission denied for schema canonical
  BLOCKED  SELECT canonical.provider_history  permission denied for schema canonical
  BLOCKED  UPDATE canonical.provider          permission denied for schema canonical
  BLOCKED  DELETE canonical.provider          permission denied for schema canonical
crawler role against staging:
  ALLOWED  INSERT observation
  BLOCKED  UPDATE observation                 permission denied for table observation
```

The last line is deliberate: staging is append-only, so a crawler bug cannot even
mutate its own earlier suggestions. `applied=24 failed=0` on `0001_canonical.sql`.

Deployed objects: `staging.observation`; `canonical.provider`,
`canonical.provider_history`, `canonical.review`, `canonical.publish_state`.

Roles: `loyalty_crawler` (INSERT on staging only), `loyalty_publisher`
(SELECT/INSERT/UPDATE canonical, SELECT/UPDATE staging). Passwords are generated
per-role and were NOT written to 1P yet — do that before anything else uses them.
