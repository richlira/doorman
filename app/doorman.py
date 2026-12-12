"""Doorman: a waitlist agent that won't quit.

Built on the CrewAI crash test of diagridio/catalyst-quickstarts (agents/crewai/crash_test.py).
The CrewAI agent runs as a durable Dapr Workflow on Diagrid: every LLM turn and every tool call
is a workflow activity whose result Diagrid records. Kill the process mid-run, restart it with the
same app ID, and the same instance ID resumes from the last recorded step.

Endpoints
  POST /crash/run      start (or attach to) a run under an instance ID you choose
  POST /crash/kill     kill this process outright (demo scaffolding only)
  GET  /runs/{id}      {status, current_tool, output, steps, ...}
  GET  /invites        {sent: [{name, reason}], duplicates_ignored} from invites.db
  GET  /               health
"""

import asyncio
import functools
import json
import os
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Optional

import uvicorn
from crewai import Agent, Task
from crewai.tools import tool
from dapr.ext.workflow import DaprWorkflowClient
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from diagrid.agent.crewai import DaprWorkflowAgentRunner
from diagrid.agent.crewai import workflow as dg_workflow

# ── Data (all fictional) ─────────────────────────────────────
HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
WAITLIST = json.loads((DATA / "waitlist.json").read_text())
EVENT = json.loads((DATA / "event.json").read_text())
PEOPLE = {p["id"]: p for p in WAITLIST}
DB_PATH = Path(os.environ.get("DOORMAN_DB", HERE / "invites.db"))
MODEL = os.environ.get("DOORMAN_MODEL", "anthropic/claude-sonnet-5-5")
INVITE_PAUSE = float(os.environ.get("INVITE_PAUSE_SECONDS", "0.6"))
# Community graph in Relate (by Neo4j). Off by default: with it off nothing below changes.
GRAPH = os.environ.get("DOORMAN_GRAPH") == "1"
if GRAPH:
    import graph as community_graph


# ── invites.db: the deduplicating "send" service + step log ──
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init_db() -> None:
    with closing(db()) as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS invites (
              idempotency_key TEXT PRIMARY KEY,   -- instance_id:person_id
              run_id TEXT NOT NULL,
              event_id TEXT NOT NULL,
              person_id TEXT NOT NULL,
              name TEXT, email TEXT, company TEXT, role TEXT,
              reason TEXT,
              sent_at REAL,
              worker_pid INTEGER
            );
            CREATE TABLE IF NOT EXISTS duplicates (
              run_id TEXT NOT NULL,
              idempotency_key TEXT NOT NULL,
              person_id TEXT NOT NULL,
              at REAL,
              worker_pid INTEGER
            );
            CREATE TABLE IF NOT EXISTS steps (
              seq INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id TEXT NOT NULL,
              kind TEXT NOT NULL,          -- llm | tool
              name TEXT NOT NULL,
              status TEXT NOT NULL,        -- running | done | error | interrupted
              started_at REAL,
              ended_at REAL,
              worker_pid INTEGER
            );
            """
        )
        # A step still marked running belongs to a process that died. Say so, so /runs
        # can show which step was interrupted and which one Diagrid retried.
        con.execute(
            "UPDATE steps SET status='interrupted', ended_at=? WHERE status='running'",
            (time.time(),),
        )


def step_start(run_id: str, kind: str, name: str) -> int:
    with closing(db()) as con:
        cur = con.execute(
            "INSERT INTO steps(run_id, kind, name, status, started_at, worker_pid) "
            "VALUES (?,?,?,?,?,?)",
            (run_id, kind, name, "running", time.time(), os.getpid()),
        )
        return cur.lastrowid


def step_end(seq: int, status: str) -> None:
    with closing(db()) as con:
        con.execute(
            "UPDATE steps SET status=?, ended_at=? WHERE seq=?", (status, time.time(), seq)
        )


# The tools only get the arguments the LLM chose. The instance ID travels in the activity
# context, so the activity wrappers below park it here for the tool running on this thread.
_current = threading.local()


def current_run_id() -> str:
    return getattr(_current, "run_id", None) or "unknown-run"


def _tracked(kind: str, fn):
    """Wrap a Diagrid activity: record the step in invites.db and expose the instance ID."""

    @functools.wraps(fn)
    def wrapped(ctx, input_data):
        run_id = getattr(ctx, "workflow_id", None) or input_data.get("session_id") or "unknown-run"
        if kind == "tool":
            name = (input_data.get("tool_call") or {}).get("name", "tool")
        else:
            name = "claude_thinking"
        _current.run_id = run_id
        seq = step_start(run_id, kind, name)
        try:
            out = fn(ctx, input_data)
            step_end(seq, "done")
            return out
        except BaseException:
            step_end(seq, "error")
            raise
        finally:
            _current.run_id = None

    return wrapped


tracked_llm_activity = _tracked("llm", dg_workflow.call_llm_activity)
tracked_tool_activity = _tracked("tool", dg_workflow.execute_tool_activity)


class DoormanRunner(DaprWorkflowAgentRunner):
    """Same runner as the quickstart; only the activities are wrapped for step tracking.
    The workflow itself is Diagrid's deterministic agent_workflow, untouched."""

    def _register_workflow_components(self) -> None:
        self._workflow_runtime.register_workflow(
            dg_workflow.agent_workflow, name=self.workflow_name
        )
        self._workflow_runtime.register_activity(
            tracked_llm_activity, name="call_llm_activity"
        )
        self._workflow_runtime.register_activity(
            tracked_tool_activity, name="execute_tool_activity"
        )


# ── Self-kill (demo scaffolding, same idea as the quickstart) ─
# Recorded by the request that schedules a run, consumed by the step that acts on it. A fresh
# process after the restart starts disarmed, so the retried step never kills twice.
_self_kill: dict = {"seconds": None, "after_invites": None}


def _kill_now(why: str) -> None:
    print(f">>> crash: killing this process ({why})", flush=True)
    os._exit(1)


def _arm_self_kill(delay_seconds: int) -> None:
    def _kill() -> None:
        time.sleep(delay_seconds)
        _kill_now(f"{delay_seconds}s into review_history, as asked by kill_after_seconds")

    threading.Thread(target=_kill, daemon=True).start()


# ── Tools (each one runs as a durable Dapr workflow activity) ─
@tool("get_waitlist")
def get_waitlist(event_id: str) -> str:
    """Step 1. Read the event rules and the full waitlist. Call this first, once."""
    print(f">>> TOOL 1 get_waitlist: reading {len(WAITLIST)} people for {EVENT['event_id']}", flush=True)
    people = [
        {k: p[k] for k in ("id", "name", "company", "role", "building", "first_time")}
        for p in WAITLIST
    ]
    print(">>> TOOL 1 COMPLETE", flush=True)
    return json.dumps({"event": EVENT, "waitlist": people})


@tool("review_history")
def review_history(person_ids: str) -> str:
    """Step 2. Review the community history (events attended, no-shows) of the candidates.
    Pass a comma-separated list of person ids, e.g. "p01,p02,p05". Call this once."""
    delay = int(os.environ.get("CRASH_DELAY_SECONDS", "10"))
    ids = [i.strip() for i in str(person_ids).replace("[", "").replace("]", "").replace('"', "").split(",") if i.strip()]
    armed, _self_kill["seconds"] = _self_kill["seconds"], None
    if armed:
        print(f">>> TOOL 2 review_history: {len(ids)} people over ~{delay}s. "
              f"This process kills itself {armed}s in. It resumes on restart.", flush=True)
        _arm_self_kill(armed)
    else:
        print(f">>> TOOL 2 review_history: {len(ids)} people over ~{delay}s "
              "(kill the worker now to test recovery)", flush=True)
    time.sleep(delay)
    if GRAPH:
        try:
            history = community_graph.history(ids)
            print(f">>> TOOL 2 COMPLETE: history for {len(history)} people (from the Relate graph)", flush=True)
            return json.dumps({"history": history, "source": "Neo4j Relate community graph"})
        except Exception as e:
            print(f">>> graph read failed, falling back to waitlist.json: {e}", flush=True)
    history = []
    for pid in ids:
        p = PEOPLE.get(pid)
        if not p:
            continue
        history.append({
            "id": pid,
            "events_attended": p["events_attended"],
            "no_shows": p["no_shows"],
            "first_time": p["first_time"],
        })
    print(f">>> TOOL 2 COMPLETE: history for {len(history)} people", flush=True)
    return json.dumps({"history": history})


@tool("send_invites")
def send_invites(invites: str) -> str:
    """Step 3. Send the invitations, once. Pass a JSON array string like
    [{"person_id": "p01", "reason": "one short sentence"}, ...] with exactly the event capacity.
    Safe to retry: each person is invited at most once per run."""
    run_id = current_run_id()
    try:
        items = json.loads(invites) if isinstance(invites, str) else invites
        if isinstance(items, dict):
            items = items.get("invites", [])
    except Exception as e:  # tell the model, let it fix the call
        return f"Error: invites must be a JSON array string: {e}"

    capacity = int(EVENT["capacity"])
    after = _self_kill["after_invites"]
    _self_kill["after_invites"] = None
    print(f">>> TOOL 3 send_invites: {len(items)} requested, capacity {capacity}, run {run_id}"
          + (f" (this process kills itself after {after} new invites)" if after else ""), flush=True)

    sent, dup, skipped, new_count = [], [], [], 0
    for item in items[:capacity]:
        pid = str(item.get("person_id", "")).strip()
        p = PEOPLE.get(pid)
        if not p:
            skipped.append(pid)
            continue
        key = f"{run_id}:{pid}"  # the stable idempotency key
        with closing(db()) as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO invites(idempotency_key, run_id, event_id, person_id, name, "
                "email, company, role, reason, sent_at, worker_pid) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (key, run_id, EVENT["event_id"], pid, p["name"], p["email"], p["company"],
                 p["role"], str(item.get("reason", ""))[:300], time.time(), os.getpid()),
            )
            if cur.rowcount == 0:
                con.execute(
                    "INSERT INTO duplicates(run_id, idempotency_key, person_id, at, worker_pid) "
                    "VALUES (?,?,?,?,?)",
                    (run_id, key, pid, time.time(), os.getpid()),
                )
                dup.append(p["name"])
                print(f">>>   duplicate ignored: {p['name']} (key {key})", flush=True)
                continue
        if GRAPH:
            # Provenance, written by code (never by the model), only for a new invitation.
            try:
                community_graph.record_invite(pid, EVENT["event_id"], key, run_id,
                                              str(item.get("reason", ""))[:300])
            except Exception as e:
                print(f">>>   graph: INVITED not recorded for {pid}: {e}", flush=True)
        sent.append(p["name"])
        new_count += 1
        print(f">>>   INVITE sent to {p['name']} (key {key})", flush=True)
        time.sleep(INVITE_PAUSE)
        if after and new_count >= after:
            _kill_now(f"after {after} invites, as asked by kill_after_invites")
    print(f">>> TOOL 3 COMPLETE: {len(sent)} sent, {len(dup)} duplicates ignored", flush=True)
    return json.dumps({
        "sent": sent,
        "duplicates_ignored": dup,
        "unknown_ids": skipped,
        "note": "Invitations are done. Write the final summary now; do not call send_invites again.",
    })


# ── Agent ────────────────────────────────────────────────────
agent = Agent(
    role="Doorman",
    goal="Choose who gets a seat at the event from the waitlist, explain why, and invite them exactly once.",
    backstory=(
        "You are the doorman of an AI builders meetup with a long waitlist. Always work in this order, "
        "calling each tool exactly once:\n"
        "1. get_waitlist with the event id.\n"
        "2. review_history with the comma-separated ids of the 16 to 20 strongest candidates.\n"
        "3. send_invites with a JSON array string of exactly `capacity` objects "
        '{"person_id": ..., "reason": ...}. Each reason is one short, specific sentence about that person.\n'
        "Then answer with a short summary listing who was invited. Never skip a step. "
        "Refer to people by name or with they/them; never guess anyone's gender."
    ),
    tools=[get_waitlist, review_history, send_invites],
    llm=MODEL,
    verbose=True,
)

runner = DoormanRunner(name="doorman", agent=agent, max_iterations=10)
workflow_client = DaprWorkflowClient()
CRASH_WAIT_SECONDS = int(os.environ.get("CRASH_WAIT_SECONDS", "240"))


def default_prompt() -> str:
    return (
        f"Fill the {EVENT['capacity']} seats of '{EVENT['title']}' (event id {EVENT['event_id']}). "
        "Criteria: " + " ".join(EVENT["criteria"])
    )


# ── FastAPI server ───────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if GRAPH:
        print(f">>> Relate graph seeded: {community_graph.seed(WAITLIST, EVENT)}", flush=True)
    runner.start()
    await asyncio.sleep(1)
    print(f"Doorman worker pid {os.getpid()} ready, model {MODEL}", flush=True)
    yield
    runner.shutdown()


app = FastAPI(lifespan=lifespan)
# The deck is a local file, so its fetches carry Origin: null. Allow any origin.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.get("/")
async def read_root():
    return {"message": "Doorman is up", "worker_pid": os.getpid(), "model": MODEL}


class CrashRunRequest(BaseModel):
    id: Optional[str] = None
    prompt: Optional[str] = None
    # Kill this process N seconds into review_history (step 2).
    kill_after_seconds: Optional[int] = None
    # Kill this process after N new invitations inside send_invites (step 3).
    kill_after_invites: Optional[int] = None
    # False: return 202 right after scheduling, and poll GET /runs/{id}.
    wait: bool = True


def crash_response(instance_id, result=None, message=None, status_code: int = 200):
    return JSONResponse(status_code=status_code,
                        content={"id": instance_id, "result": result, "message": message})


async def _schedule(req: CrashRunRequest) -> bool:
    """Schedule a new run, or return False if the instance already exists (attach)."""
    for attempt in range(1, 5):
        existing = await asyncio.to_thread(workflow_client.get_workflow_state, req.id)
        if existing is not None:
            return False
        try:
            task = Task(
                description=req.prompt or default_prompt(),
                expected_output="A short summary of who was invited and why.",
                agent=agent,
            )
            stream = runner.run_async(task=task, session_id=req.id, workflow_id=req.id)
            await anext(stream)
            await stream.aclose()
            return True
        except Exception as e:
            # First creation right after the worker connects can fail with
            # "context canceled". Re-read the state and try again.
            if "context canceled" in str(e) and attempt < 4:
                print(f">>> schedule {req.id}: context canceled, retry {attempt}", flush=True)
                await asyncio.sleep(1.5)
                continue
            raise
    return False


TERMINAL = ("COMPLETED", "FAILED", "TERMINATED")


async def _wait_terminal(instance_id: str, timeout: int):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = await asyncio.to_thread(workflow_client.get_workflow_state, instance_id)
        if state is not None and any(t in str(state.runtime_status) for t in TERMINAL):
            return state
        await asyncio.sleep(1.5)
    raise TimeoutError()


@app.post("/crash/run")
async def crash_run(req: CrashRunRequest):
    if not req.id or not req.id.strip():
        return crash_response(req.id, message="id is required", status_code=400)
    try:
        scheduled = await _schedule(req)
        if scheduled:
            _self_kill["seconds"] = req.kill_after_seconds if (req.kill_after_seconds or 0) > 0 else None
            _self_kill["after_invites"] = req.kill_after_invites if (req.kill_after_invites or 0) > 0 else None
            print(f">>> Scheduled run {req.id} on worker pid {os.getpid()}", flush=True)
        else:
            print(f">>> Attaching to the existing run {req.id} instead of starting a second one", flush=True)
        if not req.wait:
            return crash_response(req.id, message="scheduled" if scheduled else "attached", status_code=202)
        # Poll instead of wait_for_workflow_completion: the long-held wait RPC gets
        # cancelled by the gateway after about a minute, and an agent run takes longer.
        state = await _wait_terminal(req.id, CRASH_WAIT_SECONDS)
    except TimeoutError:
        return crash_response(req.id, message=f"still running as {req.id}, re-issue to attach",
                              status_code=202)
    except Exception as e:
        print(f">>> Error running {req.id}: {e}", flush=True)
        return crash_response(req.id, message=str(e), status_code=500)

    status_str = str(state.runtime_status) if state else ""
    if "COMPLETED" not in status_str:
        return crash_response(req.id, message=f"run {req.id} ended as {status_str}", status_code=500)
    payload = json.loads(state.serialized_output)
    if payload.get("status") != "completed" or payload.get("error"):
        reason = payload.get("error") or payload.get("status")
        return crash_response(req.id, message=f"run {req.id} failed: {reason}", status_code=500)
    return crash_response(req.id, result=payload.get("final_response"))


def _invite_stats(run_id: str) -> dict:
    with closing(db()) as con:
        sent = con.execute("SELECT COUNT(*) FROM invites WHERE run_id=?", (run_id,)).fetchone()[0]
        dups = con.execute("SELECT COUNT(*) FROM duplicates WHERE run_id=?", (run_id,)).fetchone()[0]
    return {"invites_sent": sent, "duplicates_ignored": dups}


@app.get("/runs/{run_id}")
async def get_run(run_id: str):
    state = await asyncio.to_thread(workflow_client.get_workflow_state, run_id, fetch_payloads=True)
    with closing(db()) as con:
        steps = [dict(r) for r in con.execute(
            "SELECT kind, name, status, started_at, ended_at, worker_pid FROM steps "
            "WHERE run_id=? ORDER BY seq", (run_id,))]
    if state is None:
        return JSONResponse(status_code=404, content={
            "id": run_id, "status": "NOT_FOUND", "current_tool": None, "output": None,
            "steps": steps, "worker_pid": os.getpid()})
    status = getattr(state.runtime_status, "name", str(state.runtime_status))
    running = [s for s in steps if s["status"] == "running"]
    current = running[-1]["name"] if running else (steps[-1]["name"] if steps and status == "RUNNING" else None)
    output, error = None, None
    if status == "COMPLETED" and state.serialized_output:
        try:
            payload = json.loads(state.serialized_output)
            output = payload.get("final_response")
            error = payload.get("error")
        except Exception:
            output = state.serialized_output
    return {
        "id": run_id,
        "status": status,
        "current_tool": current,
        "output": output,
        "error": error,
        "steps": steps,
        "worker_pid": os.getpid(),
        **_invite_stats(run_id),
    }


@app.get("/invites")
async def get_invites(run_id: Optional[str] = None):
    with closing(db()) as con:
        if not run_id:
            row = con.execute(
                "SELECT run_id FROM invites ORDER BY sent_at DESC LIMIT 1").fetchone()
            run_id = row[0] if row else None
        if not run_id:
            return {"run_id": None, "sent": [], "duplicates_ignored": 0}
        sent = [dict(r) for r in con.execute(
            "SELECT person_id, name, company, role, reason, sent_at, idempotency_key, worker_pid "
            "FROM invites WHERE run_id=? ORDER BY sent_at", (run_id,))]
        dups = [dict(r) for r in con.execute(
            "SELECT person_id, idempotency_key, at, worker_pid FROM duplicates WHERE run_id=? ORDER BY at",
            (run_id,))]
    return {"run_id": run_id, "event_id": EVENT["event_id"], "sent": sent,
            "duplicates_ignored": len(dups), "duplicates": dups}


@app.post("/crash/kill")
async def crash_kill():
    # Demo scaffolding only: an unauthenticated endpoint that kills the process.
    print(">>> /crash/kill: killing this process to simulate a worker crash", flush=True)
    os._exit(1)


if __name__ == "__main__":
    uvicorn.run(app, host=os.environ.get("APP_HOST", "127.0.0.1"),
                port=int(os.environ.get("APP_PORT", "4612")))
