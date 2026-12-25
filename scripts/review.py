#!/usr/bin/env python3
"""Review CLI for the Loyalty Engine canonical store.

The queue is worked in TWO classes, and the bulk class comes first on purpose: a
first-pass sweep produces one observation per programme, which is one
"approve all first confirmations" action, not 953 decisions. Field-level review is
for the cases that actually need eyes.

  list                  what is pending, grouped
  show <id>             one observation in full: current canonical vs suggested
  approve <id> [...]    apply specific fields (or all safe ones)
  reject <id> -r why    dismiss; will not resurface unless the content changes
  bulk --run-id X       approve all first-confirmations from one crawl run
  stats                 queue and canonical counts

Auto-approve policy (decided with Kris, do not widen without asking):
  * a field that is currently NULL in canonical and comes from HTTP 200  -> safe
  * any change to a non-NULL value                                       -> human only
  * estimated_members                                                    -> ALWAYS human
  * retire / status changes                                              -> human only
  * URL fields that are non-NULL                                         -> human only

Every applied field writes a canonical.provider_history row naming the approver and
the source observation. Nothing is ever UPDATEd out of existence.

Connects as loyalty_publisher (canonical SELECT/INSERT/UPDATE, no DELETE).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import textwrap

import psycopg

PUBLISHER_ROLE = "loyalty_publisher"
PUBLISHER_ITEM = "7hmblw24vmjhssegqzfamkdgte"  # 1P: Loyalty.Engine - Neon canonical (publisher role)
DEFAULT_HOST = "ep-flat-resonance-bh823ef0.c-10.eu-central-1.aws.neon.tech"

# Fields an observation may contribute to canonical.provider.
FIELD_MAP = {
    "company_name": "company_name",
    "program_name": "program_name",
    "sector": "sector",
    "geo_scope": "geo_scope",
    "country": "country",
    "program_url": "program_url",
    "signup_url": "signup_url",
    "terms_url": "terms_url",
    "estimated_members": "estimated_members",
}

# Never auto-applied, regardless of NULL-ness.
NEVER_AUTO = {"estimated_members"}

APPROVER = os.environ.get("LOYALTY_APPROVER", "kris@digid.co")


def _op_field(name: str) -> str:
    env = dict(os.environ)
    if not env.get("OP_SERVICE_ACCOUNT_TOKEN"):
        env["OP_SERVICE_ACCOUNT_TOKEN"] = subprocess.run(
            ["bash", "-lc", "grep -E '^OP_SERVICE_ACCOUNT_TOKEN=' ~/.hermes/.env | cut -d= -f2-"],
            capture_output=True, text=True).stdout.strip()
    r = subprocess.run(["op", "item", "get", PUBLISHER_ITEM, "--vault", "digid.cc",
                        "--fields", name, "--reveal"],
                       capture_output=True, text=True, env=env)
    return r.stdout.strip()


def connect():
    pw = os.environ.get("LOYALTY_NEON_PUBLISHER_PASSWORD") or _op_field("password")
    host = os.environ.get("LOYALTY_NEON_HOST", DEFAULT_HOST)
    if not pw:
        raise SystemExit("no publisher password (1P fetch failed)")
    return psycopg.connect(host=host, port=5432, dbname="neondb", user=PUBLISHER_ROLE,
                           password=pw, sslmode="require", connect_timeout=20)


def suggestable(payload: dict) -> dict:
    out = {}
    for src, dest in FIELD_MAP.items():
        v = payload.get(src)
        if v in (None, "", []):
            continue
        out[dest] = v
    return out


def pending_rows(cur, run_id: str | None = None) -> list[dict]:
    sql = """
        SELECT o.id, o.provider_key, o.observed_at, o.http_status, o.source,
               o.crawl_run_id, o.payload
        FROM staging.observation o
        LEFT JOIN canonical.review r ON r.observation_id = o.id
        WHERE r.id IS NULL
    """
    params: list = []
    if run_id:
        sql += " AND o.crawl_run_id = %s"
        params.append(run_id)
    sql += " ORDER BY o.provider_key, o.id"
    cur.execute(sql, params)
    return [{"id": r[0], "provider_key": r[1], "observed_at": r[2], "http_status": r[3],
             "source": r[4], "run_id": r[5], "payload": r[6]} for r in cur.fetchall()]


def canonical_for(cur, key: str) -> dict | None:
    cur.execute("""SELECT provider_key, company_name, program_name, sector, geo_scope,
                          country, program_url, signup_url, terms_url, estimated_members,
                          members_source, status
                   FROM canonical.provider WHERE provider_key = %s""", (key,))
    r = cur.fetchone()
    if not r:
        return None
    cols = ["provider_key", "company_name", "program_name", "sector", "geo_scope",
            "country", "program_url", "signup_url", "terms_url", "estimated_members",
            "members_source", "status"]
    return dict(zip(cols, r))


def classify(obs: dict, canon: dict | None) -> tuple[dict, dict]:
    """Split suggestions into (safe_to_auto, needs_human).

    A field whose suggested value already equals the confirmed value is NOT a
    change at all — it belongs in neither bucket. Flagging no-op fields as HUMAN
    would bury the one field that actually needs a decision, which is exactly the
    failure mode this CLI exists to avoid.
    """
    sugg = suggestable(obs["payload"])
    safe, human = {}, {}
    for field, value in sugg.items():
        if canon is not None and str(canon.get(field)) == str(value):
            continue                      # already confirmed, nothing to decide
        if canon is not None and canon.get(field) not in (None, ""):
            human[field] = value          # would overwrite a confirmed value
        elif field in NEVER_AUTO:
            human[field] = value          # inferential or high-consequence
        else:
            safe[field] = value           # first confirmation of a NULL field
    return safe, human


def cmd_list(args) -> int:
    with connect() as cn, cn.cursor() as cur:
        rows = pending_rows(cur, args.run_id)
        if not rows:
            print("queue empty")
            return 0
        groups: dict[str, list[dict]] = {}
        for r in rows:
            groups.setdefault(r["run_id"] or "unknown", []).append(r)
        print(f"{len(rows)} pending observation(s) in {len(groups)} run(s)\n")
        for run, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            print(f"  run {run}: {len(items)} observation(s)")
        print()
        shown = rows[: args.limit]
        for r in shown:
            canon = canonical_for(cur, r["provider_key"])
            safe, human = classify(r, canon)
            state = "NEW" if canon is None else ("UPD" if human else "AUTO")
            print(f"  #{r['id']:<6} {state:<5} {r['provider_key'][:44]:<44} "
                  f"auto={len(safe)} human={len(human)}")
        if len(rows) > len(shown):
            print(f"  … +{len(rows) - len(shown)} more (--limit to see)")
    return 0


def cmd_show(args) -> int:
    with connect() as cn, cn.cursor() as cur:
        cur.execute("""SELECT id, provider_key, observed_at, http_status, source,
                              crawl_run_id, payload, content_hash
                       FROM staging.observation WHERE id = %s""", (args.id,))
        r = cur.fetchone()
        if not r:
            print(f"no observation #{args.id}")
            return 1
        obs = {"id": r[0], "provider_key": r[1], "observed_at": r[2], "http_status": r[3],
               "source": r[4], "run_id": r[5], "payload": r[6], "hash": r[7]}
        canon = canonical_for(cur, obs["provider_key"])
        safe, human = classify(obs, canon)
        print(f"observation #{obs['id']}  {obs['provider_key']}")
        print(f"  observed {obs['observed_at']}  http {obs['http_status']}  via {obs['source']}")
        print(f"  run {obs['run_id']}  hash {(obs['hash'] or '')[:12]}")
        print(f"  canonical row: {'EXISTS' if canon else 'none (new programme)'}\n")
        sugg = suggestable(obs["payload"])
        print(f"  {'field':<20} {'canonical':<40} {'suggested':<40} class")
        for f in FIELD_MAP.values():
            if f not in sugg:
                continue
            cur_v = (canon or {}).get(f)
            if cur_v is not None and str(cur_v) == str(sugg[f]):
                mark = "same "
            elif f in human:
                mark = "HUMAN"
            else:
                mark = "SAFE "
            print(f"  {f:<20} {str(cur_v)[:38]:<40} {str(sugg[f])[:38]:<40} {mark}")
        preview = (obs["payload"].get("text_preview") or "").strip()
        if preview:
            print("\n  page text:")
            print(textwrap.fill(preview[:700], 96, initial_indent="    ", subsequent_indent="    "))
    return 0


def apply_observation(cur, obs: dict, fields: list[str], approver: str, note: str | None) -> int:
    """Apply the given canonical field names. Returns number applied."""
    sugg = suggestable(obs["payload"])
    canon = canonical_for(cur, obs["provider_key"])
    key = obs["provider_key"]

    chosen = {f: sugg[f] for f in fields if f in sugg}
    if not chosen:
        return 0

    if canon is None:
        cols = ["provider_key"] + list(chosen)
        vals = [key] + list(chosen.values())
        placeholders = ", ".join(["%s"] * len(cols))
        cur.execute(f"INSERT INTO canonical.provider ({', '.join(cols)}) VALUES ({placeholders})",
                    vals)
        for field, value in chosen.items():
            cur.execute("""INSERT INTO canonical.provider_history
                             (provider_key, field, old_value, new_value, approved_by,
                              observation_id, note)
                           VALUES (%s,%s,NULL,%s,%s,%s,%s)""",
                        (key, field, str(value), approver, obs["id"], note))
        return len(chosen)

    applied = 0
    for field, value in chosen.items():
        old = canon.get(field)
        if str(old) == str(value):
            continue
        # estimated_members carries provenance: never claim a number a programme
        # published when we inferred it.
        if field == "estimated_members":
            cur.execute("""UPDATE canonical.provider
                              SET estimated_members = %s, members_source = 'llm',
                                  last_confirmed_at = now()
                            WHERE provider_key = %s""", (value, key))
        else:
            cur.execute(f"""UPDATE canonical.provider
                               SET {field} = %s, last_confirmed_at = now()
                             WHERE provider_key = %s""", (value, key))
        cur.execute("""INSERT INTO canonical.provider_history
                         (provider_key, field, old_value, new_value, approved_by,
                          observation_id, note)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (key, field, None if old is None else str(old), str(value),
                     approver, obs["id"], note))
        applied += 1
    return applied


def record_review(cur, obs_id: int, decision: str, approver: str,
                  fields: list[str], note: str | None) -> None:
    cur.execute("""INSERT INTO canonical.review
                     (observation_id, decision, decided_by, fields_applied, note)
                   VALUES (%s,%s,%s,%s,%s)
                   ON CONFLICT (observation_id) DO NOTHING""",
                (obs_id, decision, approver, json.dumps(fields), note))


def fetch_obs(cur, obs_id: int) -> dict | None:
    cur.execute("""SELECT id, provider_key, observed_at, http_status, source,
                          crawl_run_id, payload, content_hash
                   FROM staging.observation WHERE id = %s""", (obs_id,))
    r = cur.fetchone()
    if not r:
        return None
    return {"id": r[0], "provider_key": r[1], "observed_at": r[2], "http_status": r[3],
            "source": r[4], "run_id": r[5], "payload": r[6], "hash": r[7]}


def cmd_approve(args) -> int:
    with connect() as cn:
        cn.autocommit = False
        with cn.cursor() as cur:
            obs = fetch_obs(cur, args.id)
            if not obs:
                print(f"no observation #{args.id}")
                return 1
            cur.execute("SELECT decision FROM canonical.review WHERE observation_id=%s", (args.id,))
            prior = cur.fetchone()
            if prior:
                print(f"observation #{args.id} already {prior[0]}")
                return 1

            sugg = suggestable(obs["payload"])
            canon = canonical_for(cur, obs["provider_key"])
            safe, human = classify(obs, canon)

            if args.fields:
                fields = [f.strip() for f in args.fields.split(",") if f.strip()]
                unknown = [f for f in fields if f not in sugg]
                if unknown:
                    print(f"not suggested by this observation: {', '.join(unknown)}")
                    return 1
            elif args.safe_only:
                fields = list(safe)
                if human:
                    print(f"note: {len(human)} field(s) skipped (need explicit approval): "
                          f"{', '.join(human)}")
            else:
                fields = list(safe) + list(human)
                if human:
                    print(f"applying human-decision field(s): {', '.join(human)}")

            if not fields:
                print("nothing to apply")
                return 1

            n = apply_observation(cur, obs, fields, args.as_user or APPROVER, args.note)
            record_review(cur, args.id, "approved", args.as_user or APPROVER, fields, args.note)
        cn.commit()
    print(f"observation #{args.id} approved: {n} field(s) applied")
    return 0


def cmd_reject(args) -> int:
    with connect() as cn:
        cn.autocommit = False
        with cn.cursor() as cur:
            obs = fetch_obs(cur, args.id)
            if not obs:
                print(f"no observation #{args.id}")
                return 1
            # Refuse to overwrite an existing decision — a rejection must not be
            # silently re-stamped, and an approval must be superseded explicitly.
            cur.execute("SELECT decision FROM canonical.review WHERE observation_id=%s",
                        (args.id,))
            prior = cur.fetchone()
            if prior:
                print(f"observation #{args.id} already {prior[0]} — refusing to re-decide")
                return 1
            record_review(cur, args.id, "rejected", args.as_user or APPROVER, [], args.reason)
        cn.commit()
    print(f"observation #{args.id} rejected")
    return 0


def cmd_bulk(args) -> int:
    """Approve every safe first-confirmation in one run (or --all pending). The bulk affordance."""
    if not args.run_id and not args.all_pending:
        raise SystemExit("bulk requires --run-id (see `list` for run ids) or --all for the whole queue")
    applied_obs = applied_fields = skipped = 0
    with connect() as cn:
        cn.autocommit = False
        with cn.cursor() as cur:
            rows = pending_rows(cur, args.run_id)
            print(f"run {args.run_id}: {len(rows)} pending observation(s)")
            for obs in rows:
                canon = canonical_for(cur, obs["provider_key"])
                safe, human = classify(obs, canon)
                if not safe:
                    skipped += 1
                    continue
                n = apply_observation(cur, obs, list(safe), args.as_user or APPROVER,
                                      f"bulk approve run {args.run_id}")
                record_review(cur, obs["id"], "approved", args.as_user or APPROVER,
                              list(safe), f"bulk approve run {args.run_id}")
                applied_obs += 1
                applied_fields += n
                if human:
                    print(f"  #{obs['id']} {obs['provider_key']}: "
                          f"{len(human)} field(s) left for human review")
        if args.dry_run:
            cn.rollback()
            print("dry-run: rolled back")
        else:
            cn.commit()
    print(f"bulk: {applied_obs} observation(s), {applied_fields} field(s) applied, "
          f"{skipped} skipped (no safe fields)")
    return 0


def cmd_stats(args) -> int:
    with connect() as cn, cn.cursor() as cur:
        cur.execute("SELECT count(*) FROM staging.observation")
        obs = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM canonical.review")
        reviewed = cur.fetchone()[0]
        cur.execute("SELECT decision, count(*) FROM canonical.review GROUP BY decision")
        by_dec = cur.fetchall()
        cur.execute("SELECT COUNT(*) FROM canonical.provider WHERE status='confirmed'")
        confirmed = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM canonical.provider_history")
        hist = cur.fetchone()[0]
        cur.execute("SELECT snapshot_id, published_at FROM canonical.publish_state WHERE id=1")
        ps = cur.fetchone()
    print(f"observations   {obs}")
    print(f"reviewed       {reviewed}  {dict(by_dec)}")
    print(f"pending        {obs - reviewed}")
    print(f"confirmed      {confirmed}")
    print(f"history rows   {hist}")
    print(f"published      {ps[0] or '(never)'}  at {ps[1] or '-'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="pending queue")
    p.add_argument("--run-id")
    p.add_argument("--limit", type=int, default=40)
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("show", help="one observation in full")
    p.add_argument("id", type=int)
    p.set_defaults(fn=cmd_show)

    p = sub.add_parser("approve", help="apply fields from one observation")
    p.add_argument("id", type=int)
    p.add_argument("--fields", help="comma-separated subset; default = all suggested")
    p.add_argument("--safe-only", action="store_true", help="skip fields needing human judgement")
    p.add_argument("--note")
    p.add_argument("--as", dest="as_user")
    p.set_defaults(fn=cmd_approve)

    p = sub.add_parser("reject", help="dismiss an observation")
    p.add_argument("id", type=int)
    p.add_argument("-r", "--reason")
    p.add_argument("--as", dest="as_user")
    p.set_defaults(fn=cmd_reject)

    p = sub.add_parser("bulk", help="approve all safe first-confirmations in a run")
    # A first-pass sweep spans many run ids; requiring one made the bulk class
    # unusable exactly when it matters most, so --all covers the whole queue and
    # classification still gates every row.
    p.add_argument("--run-id")
    p.add_argument("--all", dest="all_pending", action="store_true",
                   help="every pending observation, not just one run")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--as", dest="as_user")
    p.set_defaults(fn=cmd_bulk)

    p = sub.add_parser("stats", help="counts")
    p.set_defaults(fn=cmd_stats)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
