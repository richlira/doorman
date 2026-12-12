"""Read-only live view of Doorman's Relate community graph.

Run: uv run python graph_view.py   (127.0.0.1:GRAPH_VIEW_PORT, default 4615)
  GET /            the graph, drawn in SVG, refreshed every 2 s
  GET /graph.json  people, past events and INVITED edges of one run (?run_id=, default: latest run)
It never writes: every query opens the graph read-only.
"""

import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import graph

HERE = Path(__file__).resolve().parent
PEOPLE = {p["id"]: p for p in json.loads((HERE / "data/waitlist.json").read_text())}
EVENT = json.loads((HERE / "data/event.json").read_text())
DB = os.environ.get("DOORMAN_DB", str(HERE / "invites.db"))
PORT = int(os.environ.get("GRAPH_VIEW_PORT", "4615"))


def latest_run() -> str | None:
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        row = con.execute("SELECT run_id FROM invites ORDER BY sent_at DESC LIMIT 1").fetchone()
        con.close()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def snapshot(run_id: str | None) -> dict:
    run_id = run_id or latest_run()
    attended = graph._run([("MATCH (p:Person)-[:ATTENDED]->(e:Event) RETURN p.id AS p, e.id AS e", None)],
                          read_only=True)
    invited = graph._run([("MATCH (p:Person)-[r:INVITED]->(e:Event) WHERE r.run_id = $rid "
                           "RETURN p.id AS p, r.reason AS reason, r.idempotency_key AS key", {"rid": run_id or ""})],
                         read_only=True)
    c = graph.counts()
    return {
        "run_id": run_id,
        "event": {"id": EVENT["event_id"], "name": EVENT.get("title", EVENT["event_id"])},
        "people": [{"id": pid, "name": p["name"]} for pid, p in PEOPLE.items()],
        "past_events": sorted({r["e"] for r in attended}),
        "attended": attended,
        "invited": invited,
        "counts": c,
    }


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Doorman · community graph</title>
<style>
  :root { --terra:#D97757; --peach:#F0A584; --cream:#FAF9F5; --ink:#141413; --gray:#8F8C84; --dim:#3D3C38; }
  html,body { margin:0; height:100%; background:var(--ink); color:var(--cream); overflow:hidden;
    font-family:"Anthropic Serif Text", Georgia, serif; }
  .hud { position:absolute; left:28px; top:20px; }
  .big { font-family:"Anthropic Serif Display", Georgia, serif; font-size:84px; line-height:.9; color:var(--terra); }
  .k { font-family:"Anthropic Sans Display","Helvetica Neue",Arial,sans-serif; font-weight:600; font-size:12px;
    letter-spacing:.2em; text-transform:uppercase; color:var(--gray); }
  .mono { font-family:ui-monospace,Menlo,monospace; font-size:17px; color:var(--cream); margin-top:6px; }
  .side { position:absolute; right:28px; top:22px; text-align:right; }
  .side .n { font-family:"Anthropic Serif Display", Georgia, serif; font-size:30px; line-height:1; color:var(--cream); }
  .side > div { margin-bottom:12px; }
  .legend { position:absolute; left:28px; bottom:16px; right:28px; display:flex; gap:26px;
    font-family:"Anthropic Sans Display",Arial,sans-serif; font-size:13px; color:var(--gray); }
  .legend i { display:inline-block; width:22px; height:3px; vertical-align:middle; margin-right:8px; border-radius:2px; }
  svg { position:absolute; inset:0; width:100%; height:100%; }
  .att { stroke:#2E2D2A; stroke-width:1; fill:none; }
  .att.hl { stroke:#5A4A40; }
  .pe { fill:#2E2D2A; stroke:#4A4844; stroke-width:1.5; }
  .p { fill:var(--dim); transition:fill .4s; }
  .nm { font-family:"Anthropic Sans Display",Arial,sans-serif; font-size:13px; fill:var(--cream); font-weight:600; opacity:0; transition:opacity .5s; }
  .inv { stroke:var(--terra); stroke-width:3; fill:none; stroke-dasharray:1; stroke-dashoffset:1; opacity:0; }
  .flow { stroke:var(--peach); stroke-width:3; fill:none; stroke-dasharray:.02 .06; opacity:0; }
  g.on .inv { opacity:1; animation:draw .9s ease-out forwards; filter:url(#glow); }
  g.on .flow { opacity:.9; animation:flow 1.6s linear infinite; animation-delay:.9s; }
  g.on .p { fill:var(--terra); filter:url(#glow); }
  g.on .ring { animation:ping 1.4s ease-out 1; }
  g.on .nm { opacity:1; }
  .ring { fill:none; stroke:var(--terra); stroke-width:2; opacity:0; transform-box:fill-box; transform-origin:center; }
  @keyframes draw { to { stroke-dashoffset:0; } }
  @keyframes flow { to { stroke-dashoffset:-.08; } }
  @keyframes ping { 0% { opacity:.9; transform:scale(1); } 100% { opacity:0; transform:scale(3.2); } }
  .ev { fill:var(--terra); filter:url(#glow); }
  .evt { fill:var(--cream); font-family:"Anthropic Sans Display",Arial,sans-serif; font-weight:700; font-size:15px; letter-spacing:.04em; }
  .halo { fill:none; stroke:var(--terra); stroke-width:1.5; opacity:.5; transform-box:fill-box; transform-origin:center; animation:breathe 2.6s ease-in-out infinite; }
  body.compact .big { font-size:52px; } body.compact .side, body.compact .legend { display:none; } body.compact .hud { left:16px; top:12px; }
  body.compact .nm { font-size:16px; }
  @keyframes breathe { 50% { transform:scale(1.12); opacity:.15; } }
</style></head><body>
<svg id="g" viewBox="0 0 1200 620" preserveAspectRatio="xMidYMid meet">
  <defs><filter id="glow" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="3.5" result="b"/>
    <feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>
  <g id="layer"></g>
</svg>
<div class="hud"><div class="big" id="ninv">0</div><div class="k">Invited in this run</div><div class="mono" id="run">-</div></div>
<div class="side">
  <div><div class="n" id="npe">0</div><div class="k">People</div></div>
  <div><div class="n" id="natt">0</div><div class="k">Past attendances</div></div>
  <div><div class="n">Relate</div><div class="k">by Neo4j</div></div>
</div>
<div class="legend"><span><i style="background:#4A4844"></i>attended a past event (read in step 2)</span>
  <span><i style="background:var(--terra)"></i>INVITED, written by code, one per key</span></div>
<script>
const run = new URLSearchParams(location.search).get('run_id');
if (new URLSearchParams(location.search).get('compact')) document.body.classList.add('compact');
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const cx = 600, cy = 318; let built = false, shownRun = null;
function build(d) {
  const L = document.getElementById('layer'); let s = '';
  const pos = {}, n = d.people.length;
  d.people.forEach((p, i) => { const a = -Math.PI / 2 + (i + .5) * 2 * Math.PI / n;
    pos[p.id] = [cx + 250 * Math.cos(a), cy + 205 * Math.sin(a), a]; });
  const evp = {}, m = d.past_events.length;
  d.past_events.forEach((e, i) => { const a = Math.PI * (0.62 + 0.76 * i / Math.max(1, m - 1));
    evp[e] = [cx + 520 * Math.cos(a) * -1 * (i % 2 ? 1 : 1), cy + 300 * Math.sin(a) * 0 + (i - (m - 1) / 2) * 62]; });
  // past events: a column on each side, alternating
  d.past_events.forEach((e, i) => { const left = i % 2 === 0, k = Math.floor(i / 2), rows = Math.ceil(m / 2);
    evp[e] = [left ? 70 : 1130, cy + (k - (rows - 1) / 2) * 92]; });
  d.attended.forEach(r => { const a = pos[r.p], b = evp[r.e]; if (!a || !b) return;
    const mx = (a[0] + b[0]) / 2, my = (a[1] + b[1]) / 2 - 30;
    s += `<path class="att" data-p="${r.p}" d="M${a[0]} ${a[1]} Q${mx} ${my} ${b[0]} ${b[1]}"/>`; });
  d.past_events.forEach(e => { const [x, y] = evp[e]; s += `<circle class="pe" cx="${x}" cy="${y}" r="9"/>`; });
  d.people.forEach(p => { const [x, y, a] = pos[p.id], right = Math.cos(a) >= 0;
    const lx = x + Math.cos(a) * 18, ly = y + Math.sin(a) * 14 + 4;
    s += `<g id="n-${p.id}"><path class="inv" pathLength="1" d="M${cx} ${cy} L${x} ${y}"/>` +
         `<path class="flow" pathLength="1" d="M${cx} ${cy} L${x} ${y}"/>` +
         `<circle class="ring" cx="${x}" cy="${y}" r="8"/><circle class="p" cx="${x}" cy="${y}" r="7"><title>${esc(p.name)}</title></circle>` +
         `<text class="nm" x="${lx}" y="${ly}" text-anchor="${right ? 'start' : 'end'}">${esc(p.name)}</text></g>`; });
  s += `<rect class="halo" x="${cx - 128}" y="${cy - 34}" width="256" height="68" rx="20"/>` +
       `<rect class="ev" x="${cx - 120}" y="${cy - 28}" width="240" height="56" rx="16"/>` +
       `<text class="evt" x="${cx}" y="${cy + 5}" text-anchor="middle">${esc(d.event.name)}</text>`;
  L.innerHTML = s; built = true;
}
async function tick() {
  let d; try { d = await (await fetch('graph.json' + (run ? '?run_id=' + encodeURIComponent(run) : ''), {cache:'no-store'})).json(); } catch (_) { return; }
  if (!d.people) return;
  if (!built) build(d);
  if (d.run_id !== shownRun) { document.querySelectorAll('#layer g.on').forEach(g => g.classList.remove('on')); shownRun = d.run_id; }
  const inv = new Set(d.invited.map(r => r.p));
  let delay = 0;
  inv.forEach(pid => { const g = document.getElementById('n-' + pid); if (g && !g.classList.contains('on')) {
    setTimeout(() => g.classList.add('on'), delay); delay += 140; } });
  document.querySelectorAll('.att').forEach(a => a.classList.toggle('hl', inv.has(a.dataset.p)));
  document.getElementById('run').textContent = d.run_id || 'no run yet';
  document.getElementById('ninv').textContent = d.invited.length;
  document.getElementById('npe').textContent = d.people.length;
  document.getElementById('natt').textContent = (d.counts.relationships || {}).ATTENDED || 0;
}
tick(); setInterval(tick, 2000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if u.path == "/graph.json":
            try:
                rid = (parse_qs(u.query).get("run_id") or [None])[0]
                return self._send(200, json.dumps(snapshot(rid)), "application/json")
            except Exception as e:  # graph busy or missing: say so, the page keeps the last drawing
                return self._send(503, json.dumps({"error": str(e)}), "application/json")
        self._send(404, "{}", "application/json")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"graph view on http://127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
