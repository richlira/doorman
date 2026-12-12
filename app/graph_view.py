"""Read-only live view of Doorman's Relate community graph.

Run: uv run python graph_view.py   (127.0.0.1:GRAPH_VIEW_PORT, default 4615)
  GET /               the graph, drawn in SVG (3D, drag to spin, scroll to zoom), refreshed every 2 s
  GET /graph.json     people, past events and INVITED edges of one run (?run_id=, default: latest run)
  GET /timeline       the crash on the record: Diagrid's workflow history next to the worker's step log
  GET /timeline.json  the data behind it (Diagrid history read with `diagrid workflow get`)
It never writes: every query opens the graph and invites.db read-only.
"""

import glob
import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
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
  html,body { margin:0; height:100%; background:var(--ink); color:var(--cream); overflow:hidden; user-select:none;
    font-family:"Anthropic Serif Text", Georgia, serif; cursor:grab; }
  body.dragging { cursor:grabbing; }
  .hud { position:absolute; left:28px; top:20px; pointer-events:none; }
  .big { font-family:"Anthropic Serif Display", Georgia, serif; font-size:84px; line-height:.9; color:var(--terra); }
  .k { font-family:"Anthropic Sans Display","Helvetica Neue",Arial,sans-serif; font-weight:600; font-size:12px;
    letter-spacing:.2em; text-transform:uppercase; color:var(--gray); }
  .big + .k { margin-top:12px; }
  .mono { font-family:ui-monospace,Menlo,monospace; font-size:17px; color:var(--cream); margin-top:6px; }
  .side { position:absolute; right:28px; top:22px; text-align:right; pointer-events:none; }
  .side .n { font-family:"Anthropic Serif Display", Georgia, serif; font-size:30px; line-height:1; color:var(--cream); }
  .side > div { margin-bottom:12px; }
  .legend { position:absolute; left:28px; bottom:14px; right:28px; display:flex; gap:22px; flex-wrap:wrap; pointer-events:none;
    font-family:"Anthropic Sans Display",Arial,sans-serif; font-size:13px; color:var(--gray); }
  .legend b { display:inline-block; width:10px; height:10px; border-radius:50%; vertical-align:middle; margin-right:7px; }
  .legend i { display:inline-block; width:20px; height:3px; vertical-align:middle; margin-right:7px; border-radius:2px; }
  svg { position:absolute; inset:0; width:100%; height:100%; }
  .att { stroke:#3A3835; stroke-width:1; fill:none; }
  .att.hl { stroke:#6B5546; }
  .pe { fill:#2E2D2A; stroke:#8F8C84; stroke-width:1.5; }
  .pl { font-family:"Anthropic Sans Display",Arial,sans-serif; font-size:11px; fill:var(--gray); }
  .p { fill:#5A5853; }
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
  @keyframes breathe { 50% { transform:scale(1.12); opacity:.15; } }
  body.compact .big { font-size:52px; } body.compact .big + .k { margin-top:10px; } body.compact .side { display:none; }
  body.compact .hud { left:16px; top:12px; } body.compact .nm { font-size:16px; } body.compact .pl { font-size:14px; }
  body.compact .legend { left:auto; right:14px; top:12px; bottom:auto; flex-direction:column; align-items:flex-end; gap:5px; font-size:11px; }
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
<div class="legend">
  <span><b style="background:#5A5853"></b>person on the waitlist</span>
  <span><b style="background:#2E2D2A;border:1.5px solid #8F8C84"></b>past community event</span>
  <span><i style="background:#6B5546"></i>attended (read in step 2)</span>
  <span><i style="background:var(--terra)"></i>INVITED (written by code)</span>
  <span>drag to spin · scroll to zoom</span>
</div>
<script>
const Q = new URLSearchParams(location.search), run = Q.get('run_id');
if (Q.get('compact')) document.body.classList.add('compact');
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const cx = 600, cy = 318, F = 1000;
let yaw = 0.5, pitch = -0.32, zoom = 1, drag = null, built = false, shownRun = null;
const P3 = {}, E3 = {}, EL = {};
let ATT = [];
function proj(v) {
  const cyw = Math.cos(yaw), syw = Math.sin(yaw), cp = Math.cos(pitch), sp = Math.sin(pitch);
  const x1 = v[0] * cyw - v[2] * syw, z1 = v[0] * syw + v[2] * cyw;
  const y1 = v[1] * cp - z1 * sp, z2 = v[1] * sp + z1 * cp, s = F / (F + z2) * zoom;
  return [cx + x1 * s, cy + y1 * s, z2, s];
}
function build(d) {
  const n = d.people.length, m = d.past_events.length;
  d.people.forEach((p, i) => { const y = 1 - 2 * (i + .5) / n, r = Math.sqrt(1 - y * y), t = i * 2.39996;
    P3[p.id] = [250 * r * Math.cos(t), 210 * y, 250 * r * Math.sin(t)]; });
  d.past_events.forEach((e, i) => { const t = i * 2 * Math.PI / m; E3[e] = [440 * Math.cos(t), 70 * Math.sin(3 * t), 440 * Math.sin(t)]; });
  let s = '';
  ATT = d.attended.filter(r => P3[r.p] && E3[r.e]);
  ATT.forEach((r, k) => { s += `<path class="att" id="a${k}" data-p="${r.p}"/>`; });
  d.past_events.forEach((e, i) => { s += `<circle class="pe" id="e${i}"/><text class="pl" id="el${i}">past event ${i + 1}</text>`; });
  d.people.forEach(p => { s += `<g id="n-${p.id}"><path class="inv" pathLength="1"/><path class="flow" pathLength="1"/>` +
    `<circle class="ring" r="8"/><circle class="p"><title>${esc(p.name)}</title></circle><text class="nm">${esc(p.name)}</text></g>`; });
  s += `<rect class="halo" x="${cx - 128}" y="${cy - 34}" width="256" height="68" rx="20"/>` +
       `<rect class="ev" x="${cx - 120}" y="${cy - 28}" width="240" height="56" rx="16"/>` +
       `<text class="evt" x="${cx}" y="${cy + 5}" text-anchor="middle">${esc(d.event.name)}</text>`;
  document.getElementById('layer').innerHTML = s;
  ATT.forEach((r, k) => { r.el = document.getElementById('a' + k); });
  d.past_events.forEach((e, i) => { EL['e:' + e] = [document.getElementById('e' + i), document.getElementById('el' + i)]; });
  d.people.forEach(p => { const g = document.getElementById('n-' + p.id);
    EL[p.id] = { g, inv: g.querySelector('.inv'), flow: g.querySelector('.flow'), ring: g.querySelector('.ring'), c: g.querySelector('.p'), t: g.querySelector('.nm') }; });
  built = true;
}
function frame() {
  if (built) {
    if (!drag) yaw += 0.0035;
    const pp = {}, ep = {};
    for (const id in P3) pp[id] = proj(P3[id]);
    for (const e in E3) ep[e] = proj(E3[e]);
    for (const r of ATT) { const a = pp[r.p], b = ep[r.e]; r.el.setAttribute('d', `M${a[0].toFixed(1)} ${a[1].toFixed(1)} L${b[0].toFixed(1)} ${b[1].toFixed(1)}`); }
    for (const e in ep) { const [x, y, z, s] = ep[e], [c, t] = EL['e:' + e];
      c.setAttribute('cx', x); c.setAttribute('cy', y); c.setAttribute('r', (10 * s).toFixed(1));
      c.style.opacity = t.style.opacity = Math.max(.25, Math.min(1, 1 - z / 700));
      t.setAttribute('x', x + 14 * s); t.setAttribute('y', y + 4); }
    for (const id in pp) { const [x, y, z, s] = pp[id], o = EL[id], dd = `M${cx} ${cy} L${x.toFixed(1)} ${y.toFixed(1)}`;
      o.inv.setAttribute('d', dd); o.flow.setAttribute('d', dd);
      o.c.setAttribute('cx', x); o.c.setAttribute('cy', y); o.c.setAttribute('r', (7 * s).toFixed(1));
      o.ring.setAttribute('cx', x); o.ring.setAttribute('cy', y);
      o.c.style.opacity = Math.max(.3, Math.min(1, 1 - z / 600));
      const right = x >= cx; o.t.setAttribute('x', x + (right ? 12 : -12) * s); o.t.setAttribute('y', y + 4);
      o.t.setAttribute('text-anchor', right ? 'start' : 'end'); }
  }
  requestAnimationFrame(frame);
}
addEventListener('pointerdown', e => { drag = [e.clientX, e.clientY]; document.body.classList.add('dragging'); });
addEventListener('pointerup', () => { drag = null; document.body.classList.remove('dragging'); });
addEventListener('pointermove', e => { if (!drag) return; yaw += (e.clientX - drag[0]) * 0.008;
  pitch = Math.max(-1.3, Math.min(1.3, pitch + (e.clientY - drag[1]) * 0.008)); drag = [e.clientX, e.clientY]; });
addEventListener('wheel', e => { e.preventDefault(); zoom = Math.max(.5, Math.min(2.6, zoom * (1 - e.deltaY * 0.0012))); }, { passive: false });
// Inside the deck: keys still drive the slides.
addEventListener('keydown', e => { try { parent.postMessage({ doormanKey: e.key }, '*'); } catch (_) {} });
async function tick() {
  let d; try { d = await (await fetch('graph.json' + (run ? '?run_id=' + encodeURIComponent(run) : ''), {cache:'no-store'})).json(); } catch (_) { return; }
  if (!d.people) return;
  if (!built) build(d);
  if (d.run_id !== shownRun) { document.querySelectorAll('#layer g.on').forEach(g => g.classList.remove('on')); shownRun = d.run_id; }
  const inv = new Set(d.invited.map(r => r.p));
  let delay = 0;
  inv.forEach(pid => { const o = EL[pid]; if (o && !o.g.classList.contains('on')) { setTimeout(() => o.g.classList.add('on'), delay); delay += 140; } });
  ATT.forEach(r => r.el.classList.toggle('hl', inv.has(r.p)));
  document.getElementById('run').textContent = d.run_id && d.run_id !== '-' ? d.run_id : 'no run yet';
  document.getElementById('ninv').textContent = d.invited.length;
  document.getElementById('npe').textContent = d.people.length;
  document.getElementById('natt').textContent = (d.counts.relationships || {}).ATTENDED || 0;
}
tick(); setInterval(tick, 2000); requestAnimationFrame(frame);
</script></body></html>"""


# ── Timeline: the crash, on the record ─────────────────────────────────────
# Two records side by side: Diagrid's workflow history (read with the diagrid CLI) and the
# worker's own step log in invites.db (which process ran each step, when each invite went out).
DIAGRID = (os.environ.get("DIAGRID_BIN") or shutil.which("diagrid")
           or next(iter(sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/diagrid")))), None))
DIAGRID_PROJECT = os.environ.get("DIAGRID_PROJECT", "crewai-quickstart")
_dg_cache: dict = {}
_dg_lock = threading.Lock()


def _iso(t: str) -> float:
    from datetime import datetime
    t = t.rstrip("Z")
    if "." in t:
        a, b = t.split(".", 1)
        t = a + "." + b[:6]
    return datetime.fromisoformat(t + "+00:00").timestamp()


def diagrid_history(run_id: str) -> dict | None:
    """Activities from Diagrid's history: [{name, tool, start, end}]. Cached; refetched every 8 s until completed."""
    now = time.time()
    with _dg_lock:
        c = _dg_cache.get(run_id)
        if c and (c["done"] or now - c["at"] < 8):
            return c["data"]
    data = None
    try:
        out = subprocess.run([DIAGRID, "workflow", "get", run_id, "--id", "doorman", "-p", DIAGRID_PROJECT, "-o", "json"],
                             capture_output=True, text=True, timeout=40).stdout
        d, _ = json.JSONDecoder().raw_decode(out[out.index("{"):])
        ex = d.get("execution", d)
        hist = sorted(ex.get("history") or d.get("history") or [], key=lambda e: e.get("date") or "")
        acts, open_ = [], []
        for e in hist:
            et = e.get("eventType") or e.get("type")
            meta = str(e.get("metadata", ""))
            name = "call_llm_activity" if "call_llm_activity" in meta else "execute_tool_activity" if "execute_tool_activity" in meta else ""
            if et == "TaskScheduled":
                tool = ""
                if name == "execute_tool_activity":
                    try:
                        tool = json.loads(e.get("input") or "{}").get("tool_call", {}).get("name", "")
                    except (ValueError, AttributeError):
                        pass
                a = {"name": name, "tool": tool, "start": _iso(e["date"]), "end": None}
                acts.append(a)
                open_.append(a)
            elif et == "TaskCompleted" and open_:
                open_.pop(0)["end"] = _iso(e["date"])
        status = str(ex.get("status", "")).lower()
        data = {"status": status, "start": _iso(ex["createdAt"]) if ex.get("createdAt") else None,
                "end": _iso(ex["endAt"]) if ex.get("endAt") and status == "completed" else None, "activities": acts}
    except Exception:
        data = None
    with _dg_lock:
        _dg_cache[run_id] = {"at": now, "done": bool(data and data["status"] == "completed"), "data": data}
    return data


def timeline(run_id: str | None) -> dict:
    run_id = run_id or latest_run()
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    steps = [dict(zip(("kind", "name", "status", "start", "end", "pid"), r)) for r in con.execute(
        "SELECT kind, name, status, started_at, ended_at, worker_pid FROM steps WHERE run_id=? ORDER BY seq", (run_id,))]
    inv = [dict(zip(("name", "at", "pid"), r)) for r in con.execute(
        "SELECT name, sent_at, worker_pid FROM invites WHERE run_id=? ORDER BY sent_at", (run_id,))]
    dup = [dict(zip(("person", "at", "pid"), r)) for r in con.execute(
        "SELECT person_id, at, worker_pid FROM duplicates WHERE run_id=? ORDER BY at", (run_id,))]
    con.close()
    for d in dup:
        d["name"] = PEOPLE.get(d["person"], {}).get("name", d["person"])
    return {"run_id": run_id, "steps": steps, "invites": inv, "duplicates": dup,
            "diagrid": diagrid_history(run_id) if run_id and run_id != "-" and DIAGRID else None, "now": time.time()}


TL_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Doorman · the crash, on the record</title>
<style>
  :root { --terra:#D97757; --cream:#FAF9F5; --ink:#141413; --sand:#E8E6DC; --sand2:#F0EEE6; --gray:#8F8C84; --ok:#3F7D58; --bad:#B8333A; }
  html,body { margin:0; height:100%; background:var(--cream); color:var(--ink); overflow:hidden; font-family:"Anthropic Serif Text", Georgia, serif; }
  svg { display:block; width:100%; height:100%; }
  .ln { font-family:"Anthropic Sans Display",Arial,sans-serif; font-weight:600; font-size:13px; letter-spacing:.16em; text-transform:uppercase; fill:var(--gray); }
  .ln2 { font-family:"Anthropic Serif Text",Georgia,serif; font-size:15px; fill:var(--ink); }
  .tick { stroke:var(--sand); } .tl { font-family:ui-monospace,Menlo,monospace; font-size:12px; fill:var(--gray); }
  .bl { font-family:"Anthropic Sans Display",Arial,sans-serif; font-weight:600; font-size:13px; fill:var(--cream); }
  .bd { font-family:"Anthropic Sans Display",Arial,sans-serif; font-weight:600; font-size:13px; fill:var(--ink); }
  .big { font-family:"Anthropic Serif Display",Georgia,serif; font-size:24px; fill:var(--ink); }
  .bad { fill:var(--bad); } .note { font-family:"Anthropic Sans Display",Arial,sans-serif; font-size:13px; fill:var(--gray); }
  .wait { font-family:"Anthropic Serif Text",Georgia,serif; font-size:22px; fill:var(--gray); }
  @keyframes blink { 50% { opacity:.35; } } .live { animation: blink 1.2s infinite; }
</style></head><body>
<svg id="t" viewBox="0 0 1200 470" preserveAspectRatio="xMidYMid meet">
  <defs><pattern id="hatch" width="10" height="10" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
    <rect width="10" height="10" fill="#F6DCDC"/><rect width="4" height="10" fill="#E9A6A8"/></pattern></defs>
  <g id="g"></g>
</svg>
<script>
const Q = new URLSearchParams(location.search), run = Q.get('run_id');
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const clock = t => new Date(t * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit' });
const X0 = 210, X1 = 1170;
const LANES = { dg: 60, wk: 190, inv: 300 };
addEventListener('keydown', e => { try { parent.postMessage({ doormanKey: e.key }, '*'); } catch (_) {} });
async function tick() {
  let d; try { d = await (await fetch('timeline.json' + (run ? '?run_id=' + encodeURIComponent(run) : ''), {cache:'no-store'})).json(); } catch (_) { return; }
  const G = document.getElementById('g');
  if (!d.steps || !d.steps.length) { G.innerHTML = `<text class="wait" x="600" y="230" text-anchor="middle">Start a run. The timeline builds itself here.</text>`; return; }
  const pids = [...new Set(d.steps.map(s => s.pid))];
  const dg = d.diagrid && d.diagrid.activities && d.diagrid.activities.length ? d.diagrid : null;
  const t0 = Math.min(d.steps[0].start, dg && dg.start ? dg.start : Infinity);
  const doneAll = d.steps.every(s => s.end);
  const tEnd = Math.max(...d.steps.map(s => s.end || d.now), ...d.invites.map(i => i.at), dg && dg.end ? dg.end : 0, doneAll ? 0 : d.now);
  const span = Math.max(10, tEnd - t0) * 1.03;
  const X = t => X0 + (t - t0) / span * (X1 - X0);
  let s = '';
  for (let k = 0; k <= span; k += span > 80 ? 10 : 5) { const x = X(t0 + k);
    s += `<line class="tick" x1="${x}" y1="40" x2="${x}" y2="400"/><text class="tl" x="${x}" y="30" text-anchor="middle">+${k}s</text>`; }
  // lane 1: Diagrid record
  s += `<text class="ln" x="0" y="${LANES.dg + 4}">Diagrid record</text><text class="ln2" x="0" y="${LANES.dg + 24}">workflow history</text>`;
  const acts = dg ? dg.activities : d.steps.map(x => ({ name: x.kind === 'llm' ? 'call_llm_activity' : 'execute_tool_activity', tool: x.kind === 'tool' ? x.name : '', start: x.start, end: x.end }));
  const seen = new Set();
  acts.forEach(a => { const key = a.tool + a.start.toFixed(0); if (!dg && a.tool === 'send_invites' && seen.has('si')) return; if (a.tool === 'send_invites') seen.add('si');
    const end = a.end || d.now, x = X(a.start), w = Math.max(4, X(end) - x), llm = a.name === 'call_llm_activity';
    const si = a.tool === 'send_invites';
    s += `<rect x="${x}" y="${LANES.dg - 16}" width="${w}" height="34" rx="7" fill="${llm ? '#E8E6DC' : si ? '#D97757' : '#141413'}" ${a.end ? '' : 'class="live"'}/>`;
    if (!llm && w > 60) s += `<text class="bl" x="${x + 8}" y="${LANES.dg + 5}">${esc(a.tool)}${si && a.end ? ' · 1 task, done once' : ''}</text>`;
    else if (llm && w > 34) s += `<text class="bd" x="${x + w / 2}" y="${LANES.dg + 5}" text-anchor="middle">Claude</text>`; });
  if (!dg) s += `<text class="note" x="${X0}" y="${LANES.dg + 44}">Diagrid history loading (from the diagrid CLI); showing the worker step log for now.</text>`;
  // lane 2: worker processes
  s += `<text class="ln" x="0" y="${LANES.wk + 4}">Worker process</text><text class="ln2" x="0" y="${LANES.wk + 24}">the OS process (PID)</text>`;
  const life = pids.map(pid => { const st = d.steps.filter(x => x.pid === pid), iv = d.invites.filter(x => x.pid === pid);
    const done = st.filter(x => x.status !== 'interrupted' && x.end);
    const start = Math.min(...st.map(x => x.start));
    const last = Math.max(...done.map(x => x.end), ...iv.map(x => x.at), ...st.filter(x => x.status === 'running').map(() => d.now), start);
    return { pid, start, last, killed: st.some(x => x.status === 'interrupted') }; });
  life.forEach((L, k) => { const x = X(L.start), w = Math.max(6, X(L.last) - x);
    s += `<rect x="${x}" y="${LANES.wk - 16}" width="${w}" height="34" rx="7" fill="#3F7D58"/>` +
         `<text class="bl" x="${x + 8}" y="${LANES.wk + 5}">pid ${L.pid}${k ? ' · restarted' : ''}</text>`;
    if (L.killed) { const kx = X(L.last);
      s += `<g><circle cx="${kx}" cy="${LANES.wk + 1}" r="15" fill="#B8333A"/><path d="M${kx - 6} ${LANES.wk - 5}l12 12M${kx + 6} ${LANES.wk - 5}l-12 12" stroke="#FAF9F5" stroke-width="3"/></g>` +
           `<text class="bad bd" x="${kx}" y="${LANES.wk - 26}" text-anchor="middle" style="fill:#B8333A">killed ${clock(L.last)}</text>`;
      const nxt = life[k + 1], gx2 = nxt ? X(nxt.start) : X(d.now);
      if (gx2 - kx > 20) s += `<rect x="${kx + 16}" y="${LANES.wk - 16}" width="${gx2 - kx - 18}" height="34" rx="7" fill="url(#hatch)" ${nxt ? '' : 'class="live"'}/>` +
        `<text class="bd" x="${(kx + gx2) / 2 + 8}" y="${LANES.wk + 46}" text-anchor="middle" style="fill:#B8333A">no worker for ${Math.round((nxt ? nxt.start : d.now) - L.last)} s</text>`; } });
  if (life.length > 1) { const kx = X(life[0].last), rx = X(life[1].start);
    s += `<line x1="${kx}" y1="40" x2="${kx}" y2="385" stroke="#B8333A" stroke-width="2" stroke-dasharray="5 5"/>` +
         `<line x1="${rx}" y1="40" x2="${rx}" y2="385" stroke="#3F7D58" stroke-width="2" stroke-dasharray="5 5"/>` +
         `<text class="bd" x="${(kx + rx) / 2}" y="${LANES.dg + 44}" text-anchor="middle" style="fill:#B8333A">Diagrid keeps this task open while no worker is alive</text>`; }
  // lane 3: invites
  s += `<text class="ln" x="0" y="${LANES.inv + 4}">Invites</text><text class="ln2" x="0" y="${LANES.inv + 24}">one key per person</text>`;
  d.invites.forEach(i => { const x = X(i.at), first = i.pid === pids[0];
    s += `<circle cx="${x}" cy="${LANES.inv}" r="9" fill="#D97757"><title>${esc(i.name)} · pid ${i.pid}</title></circle>`; });
  d.duplicates.forEach((u, k) => { const x = X(u.at) + k * 6;
    s += `<circle cx="${x}" cy="${LANES.inv + 34}" r="8" fill="none" stroke="#141413" stroke-width="2"><title>${esc(u.name)}: already invited, skipped</title></circle>`; });
  const before = d.invites.filter(i => i.pid === pids[0]).length, after = d.invites.length - before;
  if (before) { const xs = d.invites.filter(i => i.pid === pids[0]).map(i => X(i.at));
    s += `<text class="bd" x="${xs[0]}" y="${LANES.inv - 18}">${before} sent</text>`; }
  if (pids.length > 1 && after) { const xs = d.invites.filter(i => i.pid !== pids[0]).map(i => X(i.at));
    s += `<text class="bd" x="${xs[0]}" y="${LANES.inv - 18}">${after} sent after restart</text>`; }
  if (d.duplicates.length) s += `<text class="bd" x="${X(d.duplicates[0].at) + d.duplicates.length * 6 + 16}" y="${LANES.inv + 39}">${d.duplicates.length} already invited, skipped</text>`;
  // verdict
  const v = pids.length > 1
    ? `Worker killed at ${clock(life[0].last)}. Back at ${clock(life[1].start)}. Same run, same Diagrid task: ${d.invites.length} invites, 0 sent twice.`
    : doneAll ? `Finished in one process: ${d.invites.length} invites.` : 'Running...';
  s += `<line x1="0" y1="392" x2="1170" y2="392" stroke="#E8E6DC"/><text class="big" x="0" y="440">${esc(v)}</text>`;
  s += `<text class="note" x="1170" y="466" text-anchor="end">run ${esc(d.run_id)} · times are your local time</text>`;
  G.innerHTML = s;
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
        if u.path == "/timeline":
            return self._send(200, TL_PAGE, "text/html; charset=utf-8")
        if u.path == "/timeline.json":
            try:
                rid = (parse_qs(u.query).get("run_id") or [None])[0]
                return self._send(200, json.dumps(timeline(rid)), "application/json")
            except Exception as e:
                return self._send(503, json.dumps({"error": str(e)}), "application/json")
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
