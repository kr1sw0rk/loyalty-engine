#!/usr/bin/env python3
"""One-off catch-up sweep: crawl every provider that has not been crawled yet.

Differences from the daily rolling crawl:
  * No limit per invocation — it walks the remaining queue until done, but saves
    progress after each chunk so an interruption costs nothing.
  * Slower and gentler: a configurable delay between providers (default 3s), and it
    stops early if the paid lane reports it is out of credit, because past that
    point every blocked site will just burn time.
  * Parallelism is intentionally 1: this runs against third-party sites and the
    point is to get the corpus populated without being the reason a provider
    blocks us.

Progress is durable because crawl_rolling.py stamps providers.last_crawled_at on
success and crawl_blocked/next_crawl_at on failure, so a re-run resumes exactly
where the previous one stopped.

Usage (on contabo1, via /opt/loyalty-crawler/sweep.sh):
  ./sweep.sh --chunk 200 --delay 3
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
EGRESS_HOST = "152.67.86.81"
EGRESS_SECRET = "/root/.egress-secret"


def remaining() -> int:
    sys.path.insert(0, str(HERE))
    from crawl_rolling import cf_direct
    from sync_d1 import d1

    cf_direct()
    rows = d1(
        "SELECT COUNT(*) AS c FROM providers "
        "WHERE program_url IS NOT NULL AND program_url <> '' "
        "AND (next_crawl_at IS NULL OR next_crawl_at <= datetime('now'))"
    )
    return int(rows[0]["c"])


def run_chunk(chunk: int, delay: float, region: str | None) -> tuple[int, str]:
    """Run one crawl chunk. Returns (exit_code, combined_output_tail)."""
    cmd = [sys.executable, str(HERE / "crawl_rolling.py"), "--limit", str(chunk)]
    if region:
        cmd += ["--region", region]
    env = dict(os.environ)
    env["CRAWL_DELAY"] = str(delay)
    # The child must not depend on having been launched from sweep.sh. Without the
    # proxy in its environment the crawler silently goes direct, every site that
    # blocks a datacenter IP fails, and those failures look like 'blocked site'
    # rather than 'proxy never applied'. Setting it here makes any launch path work.
    if "HTTPS_PROXY" not in env and os.path.exists(EGRESS_SECRET):
        with open(EGRESS_SECRET) as fh:
            s = fh.read().strip()
        env["HTTPS_PROXY"] = f"http://x:{s}@{EGRESS_HOST}:8888"
        env["HTTP_PROXY"] = env["HTTPS_PROXY"]
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    tail = (proc.stdout + proc.stderr)[-1500:]
    return proc.returncode, tail


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chunk", type=int, default=200, help="providers per invocation")
    ap.add_argument("--delay", type=float, default=3.0, help="seconds between providers")
    ap.add_argument("--region", default=None, help="limit sweep to one geo_scope")
    ap.add_argument("--max-chunks", type=int, default=20, help="safety stop")
    ap.add_argument("--stop-on-no-credit", action="store_true", default=True)
    args = ap.parse_args()

    os.environ["CRAWL_DELAY"] = str(args.delay)
    log = HERE / "sweep.log"

    def emit(msg: str) -> None:
        line = f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {msg}"
        print(line, flush=True)
        with log.open("a") as fh:
            fh.write(line + "\n")

    start_remaining = remaining()
    emit(f"sweep start: {start_remaining} provider(s) pending, chunk={args.chunk} delay={args.delay}s")

    out_of_credit = False
    for n in range(1, args.max_chunks + 1):
        before = remaining()
        if before == 0:
            emit("nothing left to crawl")
            break
        emit(f"chunk {n}: {before} pending")
        code, tail = run_chunk(args.chunk, args.delay, args.region)
        after = remaining()
        emit(f"chunk {n} done exit={code} crawled={before - after} remaining={after}")

        if "Insufficient credits" in tail or "out-of-credit" in tail:
            out_of_credit = True
            emit("paid lane reports insufficient credits — stopping sweep "
                 "(remaining blocked sites cannot progress until top-up)")

        if after >= before:
            emit("no progress this chunk — stopping to avoid a loop")
            break
        if out_of_credit and args.stop_on_no_credit:
            break
        time.sleep(2)

    final = remaining()
    emit(f"sweep end: {start_remaining} -> {final} pending, "
         f"{start_remaining - final} crawled this run")
    if out_of_credit:
        emit("NOTE: Evomi out of credit; ~35% of sites will still 403 until topped up")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
