#!/usr/bin/env python3
"""Local review UI for the Loyalty Engine canonical queue.

A tiny stdlib HTTP server, not a framework: the review queue is a tool for one
person, and a dependency-free script on contabo1 cannot rot. It reads the queue
through the same review.py logic the CLI uses, so the two can never disagree about
what "safe" means.

Deliberately read-mostly: it shows the queue, the diff against canonical, and the
page text a decision would be based on. Actions are still explicit POSTs, and each
one is the same call the CLI makes.

Bind to 127.0.0.1 and reach it over the tailnet/SSH — this has no auth and must
never be exposed publicly.

Usage:
  python3 scripts/review_ui.py --port 8787
  ssh -L 8787:127.0.0.1:8787 contabo1    # then open http://127.0.0.1:8787
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import review  # reuse the CLI's classification so UI and CLI cannot diverge

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Loyalty review queue</title>
<style>
 :root {{ --fg:#e6e6e6; --muted:#8b8b8b; --bg:#141414; --card:#1d1d1d; --line:#2e2e2e;
          --ok:#4ade80; --warn:#fbbf24; --bad:#f87171; }}
 * {{ box-sizing:border-box; }}
 body {{ margin:0; background:var(--bg); color:var(--fg);
        font:14px/1.5 ui-sans-serif,-apple-system,Segoe UI,Roboto,sans-serif; }}
 header {{ padding:18px 24px; border-bottom:1px solid var(--line); display:flex;
           gap:24px; align-items:baseline; flex-wrap:wrap; }}
 h1 {{ font-size:16px; margin:0; font-weight:600; letter-spacing:.2px; }}
 .stats {{ color:var(--muted); font-size:13px; }}
 .stats b {{ color:var(--fg); font-weight:600; }}
 main {{ padding:24px; max-width:1100px; }}
 .run {{ margin:0 0 26px; border:1px solid var(--line); border-radius:10px;
         background:var(--card); overflow:hidden; }}
 .run-h {{ padding:10px 14px; background:#191919; border-bottom:1px solid var(--line);
           display:flex; justify-content:space-between; align-items:center; gap:12px; }}
 .run-h code {{ color:var(--muted); font-size:12px; }}
 .obs {{ padding:14px; border-bottom:1px solid var(--line); }}
 .obs:last-child {{ border-bottom:none; }}
 .obs-h {{ display:flex; justify-content:space-between; gap:12px; align-items:center;
           flex-wrap:wrap; }}
 .key {{ font-weight:600; }}
 .pill {{ font-size:11px; padding:2px 7px; border-radius:99px; border:1px solid var(--line);
          color:var(--muted); }}
 .pill.new {{ color:var(--warn); border-color:#4a3c11; }}
 table {{ width:100%; border-collapse:collapse; margin-top:10px; font-size:13px; }}
 th,td {{ text-align:left; padding:5px 8px; border-bottom:1px solid var(--line);
          vertical-align:top; }}
 th {{ color:var(--muted); font-weight:500; font-size:12px; }}
 td.v {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px;
         word-break:break-all; }}
 .same {{ color:var(--muted); }}
 .SAFE {{ color:var(--ok); }}
 .HUMAN {{ color:var(--warn); }}
 pre {{ background:#101010; border:1px solid var(--line); border-radius:6px;
        padding:10px; overflow:auto; max-height:190px; white-space:pre-wrap;
        font-size:12px; color:#bdbdbd; margin:10px 0 0; }}
 button {{ background:#262626; color:var(--fg); border:1px solid #3a3a3a;
           border-radius:6px; padding:5px 11px; font-size:12px; cursor:pointer; }}
 button:hover {{ background:#303030; }}
 button.primary {{ background:#1e3a29; border-color:#2c5a3d; }}
 button.danger {{ background:#3a1e1e; border-color:#5a2c2c; }}
 form {{ display:inline; }}
 .empty {{ color:var(--muted); padding:40px 0; text-align:center; }}
 .flash {{ margin:0 0 18px; padding:10px 14px; border-radius:8px;
           border:1px solid #2c5a3d; background:#16261c; color:#9ae6b4; }}
</style></head><body>
<header>
  <h1>Loyalty review queue</h1>
  <div class="stats">{stats}</div>
</header>
<main>{flash}{body}</main>
</body></html>
"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def render(flash: str = "") -> str:
    with review.connect() as cn, cn.cursor() as cur:
        rows = review.pending_rows(cur)
        cur.execute("SELECT count(*) FROM canonical.review")
        reviewed = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM canonical.provider WHERE status='confirmed'")
        confirmed = cur.fetchone()[0]

        stats = (f"<b>{len(rows)}</b> pending &nbsp;·&nbsp; <b>{reviewed}</b> reviewed "
                 f"&nbsp;·&nbsp; <b>{confirmed}</b> confirmed")

        if not rows:
            body = '<div class="empty">Queue is empty — nothing to review.</div>'
            return PAGE.format(stats=stats, body=body, flash=flash)

        groups: dict[str, list] = {}
        for r in rows:
            groups.setdefault(r["run_id"] or "unknown", []).append(r)

        out = []
        for run, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            item_html = []
            for r in items:
                canon = review.canonical_for(cur, r["provider_key"])
                safe, human = review.classify(r, canon)
                sugg = review.suggestable(r["payload"])
                state = "new" if canon is None else "upd"

                rows_html = []
                for f in review.FIELD_MAP.values():
                    if f not in sugg:
                        continue
                    cv = (canon or {}).get(f)
                    if cv is not None and str(cv) == str(sugg[f]):
                        cls, label = "same", "same"
                    elif f in human:
                        cls, label = "HUMAN", "human"
                    else:
                        cls, label = "SAFE", "safe"
                    rows_html.append(
                        f"<tr><td>{esc(f)}</td><td class='v'>{esc(cv)}</td>"
                        f"<td class='v'>{esc(sugg[f])}</td>"
                        f"<td class='{cls}'>{label}</td></tr>")

                preview = (r["payload"].get("text_preview") or "").strip()
                item_html.append(f"""
<div class="obs">
  <div class="obs-h">
    <div><span class="key">{esc(r['provider_key'])}</span>
      <span class="pill {state}">{state}</span>
      <span class="pill">{len(safe)} safe / {len(human)} human</span></div>
    <div>
      <form method="post" action="/bulk-safe">
        <input type="hidden" name="id" value="{r['id']}">
        <button class="primary">apply safe</button></form>
      <form method="post" action="/approve">
        <input type="hidden" name="id" value="{r['id']}">
        <button>approve all</button></form>
      <form method="post" action="/reject">
        <input type="hidden" name="id" value="{r['id']}">
        <button class="danger">reject</button></form>
    </div>
  </div>
  <table><tr><th>field</th><th>canonical</th><th>suggested</th><th>class</th></tr>
  {''.join(rows_html)}</table>
  {f'<pre>{esc(preview[:600])}</pre>' if preview else ''}
</div>""")

            out.append(f"""
<div class="run">
  <div class="run-h">
    <div><code>{esc(run)}</code> &nbsp; {len(items)} observation(s)</div>
    <form method="post" action="/bulk-run">
      <input type="hidden" name="run_id" value="{esc(run)}">
      <button class="primary">approve all safe in this run</button></form>
  </div>
  {''.join(item_html)}
</div>""")

    return PAGE.format(stats=stats, body="".join(out), flash=flash)


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: str, code: int = 200, location: str | None = None):
        data = body.encode()
        self.send_response(code)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        try:
            self._send(render(self._flash_from_query()))
        except Exception as e:
            self._send(f"<pre>error: {esc(type(e).__name__)}: {esc(e)}</pre>", 500)

    def _flash_from_query(self) -> str:
        q = urllib.parse.urlparse(self.path).query
        msg = urllib.parse.parse_qs(q).get("msg", [""])[0]
        return f'<div class="flash">{esc(msg)}</div>' if msg else ""

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        form = urllib.parse.parse_qs(self.rfile.read(n).decode())
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/bulk-run":
                run_id = form["run_id"][0]
                with review.connect() as cn:
                    cn.autocommit = False
                    with cn.cursor() as cur:
                        rows = review.pending_rows(cur, run_id)
                        n_obs = n_fields = 0
                        for obs in rows:
                            canon = review.canonical_for(cur, obs["provider_key"])
                            safe, _ = review.classify(obs, canon)
                            if not safe:
                                continue
                            n_fields += review.apply_observation(
                                cur, obs, list(safe), review.APPROVER, f"ui bulk run {run_id}")
                            review.record_review(cur, obs["id"], "approved", review.APPROVER,
                                                 list(safe), f"ui bulk run {run_id}")
                            n_obs += 1
                    cn.commit()
                msg = f"approved {n_obs} observation(s), {n_fields} field(s) from {run_id}"
                self._send("", 303, f"/?msg={urllib.parse.quote(msg)}")
                return

            obs_id = int(form["id"][0])
            with review.connect() as cn:
                cn.autocommit = False
                with cn.cursor() as cur:
                    obs = review.fetch_obs(cur, obs_id)
                    if not obs:
                        cn.rollback()
                        self._send("", 303, "/?msg=" + urllib.parse.quote(f"no observation #{obs_id}"))
                        return
                    cur.execute("SELECT decision FROM canonical.review WHERE observation_id=%s", (obs_id,))
                    prior = cur.fetchone()
                    if prior:
                        cn.rollback()
                        self._send("", 303, "/?msg=" + urllib.parse.quote(
                            f"#{obs_id} already {prior[0]} — refused"))
                        return
                    canon = review.canonical_for(cur, obs["provider_key"])
                    safe, human = review.classify(obs, canon)
                    if path == "/bulk-safe":
                        fields, decision = list(safe), "approved"
                    elif path == "/approve":
                        fields, decision = list(safe) + list(human), "approved"
                    elif path == "/reject":
                        fields, decision = [], "rejected"
                    else:
                        cn.rollback()
                        self._send("bad action", 400)
                        return
                    if path != "/reject" and not fields:
                        cn.rollback()
                        self._send("", 303, "/?msg=" + urllib.parse.quote(
                            f"#{obs_id}: nothing to apply"))
                        return
                    n = 0
                    if decision == "approved":
                        n = review.apply_observation(cur, obs, fields, review.APPROVER, "ui action")
                    review.record_review(cur, obs_id, decision, review.APPROVER, fields, "ui action")
                cn.commit()
            verb = "rejected" if decision == "rejected" else f"applied {n} field(s)"
            self._send("", 303, f"/?msg={urllib.parse.quote(f'#{obs_id} {verb}')}")
        except Exception as e:
            self._send(f"<pre>error: {esc(type(e).__name__)}: {esc(e)}</pre>", 500)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"review UI on http://{args.host}:{args.port}  (no auth — bind locally only)")
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
