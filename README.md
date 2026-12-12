# Doorman: a waitlist agent that won't quit

Built at the Durable Agents Hack Day (HackerSquad, AWS Builder Loft SF, Dec 11 2026).

![Timeline of a real run: the worker is killed after the 5th invite, a new worker picks up the same Diagrid task 23 s later, and the run ends with 12 invites and 0 sent twice](docs/img/timeline.png)

<sub>A real run, `doorman-jr80sf`. Top lane: Diagrid's workflow history. Middle: the two worker processes. Bottom: every invite, and the 5 that were skipped on the retry.</sub>

## 1. Problem and result

AI meetup organizers get hundreds of people on every waitlist. Approving them by hand takes hours.

Doorman is a CrewAI agent with Claude as its brain, running as a durable workflow on Diagrid. It:

1. Reads the waitlist and the event rules (`app/data/`).
2. Reviews the community history of the strongest candidates.
3. Invites exactly `capacity` people (12), each with a one-sentence reason written by Claude.

You can kill the worker at any point. Restart it with the same app ID and the same run (same instance ID) finishes. Nobody gets two invitations.

Expected output: 12 invitations in `invites.db`, each with a reason, plus a short summary from Claude.

![The story slide: Clawd works the door, picks 12 of 30, trips on the power cord mid-invite, a new Clawd picks up the same run and skips the 5 already invited](docs/img/story.gif)

## 2. Diagrid integration

![Architecture: the deck starts and polls the worker; the worker runs the CrewAI agent and talks to Claude, Relate and invites.db; Diagrid Catalyst saves every step and replays it after a crash](docs/img/architecture.png)

- `app/doorman.py` wraps the CrewAI agent in `DaprWorkflowAgentRunner` (Diagrid Python SDK, `diagrid[crewai]`).
- The workflow is the SDK's deterministic `agent_workflow`. Every LLM turn (`call_llm_activity`) and every tool call (`execute_tool_activity`) is a workflow activity. Diagrid records each result.
- Three tools, three durable steps:
  1. `get_waitlist`: fast, reads the list.
  2. `review_history`: slow (~10 s). This is where the demo kills the worker.
  3. `send_invites`: idempotent. The second demo kills the worker after the 5th invite.
- `DoormanRunner` only wraps the two activities to log each step (run id, tool, status, worker PID) in `invites.db`. Steps that were running when a process died are marked `interrupted` on the next start. The workflow logic is untouched.
- `app/dev-doorman.yaml` runs the worker with `diagrid dev run` under app ID `doorman`.

What Diagrid recovers: the recorded waitlist read, the recorded LLM turns, and every finished step. Only the step that was cut short runs again.

## 3. Run and recovery steps

Prerequisites: Diagrid CLI (`diagrid login`), `uv`, Python 3.11+, an Anthropic API key in your environment (`ANTHROPIC_API_KEY`).

```bash
cd app
uv sync
diagrid project create doorman --deploy-managed-kv --deploy-managed-pubsub --wait --use
diagrid agent create doorman --wait
./run-worker.sh            # = uv run diagrid dev run -f dev-doorman.yaml --approve
```

Wait for `Uvicorn running on http://127.0.0.1:4612`.

Sample input: `app/data/waitlist.json` (30 fictional people) and `app/data/event.json` (rules, 12 seats).

Start a run under an instance ID you choose. The worker kills itself 5 s into step 2:

```bash
curl -X POST http://127.0.0.1:4612/crash/run -H "Content-Type: application/json" \
  -d '{"id": "doorman-42", "kill_after_seconds": 5}'
```

The request ends with a connection reset. That is the crash. Check the run is still there:

```bash
./run-worker.sh                                  # restart, same app ID, nothing else to send
curl http://127.0.0.1:4612/runs/doorman-42       # same instance ID, status RUNNING then COMPLETED
```

You can also kill it by hand with `POST /crash/kill` or `kill -9` while step 2 runs.

To cut inside `send_invites` instead: `{"id": "doorman-43", "kill_after_invites": 5}`.

### Endpoints

| Method | Path | Returns |
|---|---|---|
| POST | `/crash/run` | `{id, result, message}`. Body: `id`, optional `kill_after_seconds`, `kill_after_invites`, `wait` (false = return 202 right away). Same id again = attach, never a second run |
| GET | `/runs/{id}` | `{status, current_tool, output, steps, worker_pid, invites_sent, duplicates_ignored}` |
| GET | `/invites?run_id=` | `{sent: [{name, company, role, reason, idempotency_key}], duplicates_ignored}` (latest run if no id) |
| POST | `/crash/kill` | kills the process (demo scaffolding only) |

CORS is open so a local `demo.html` can call the worker.

### Watch it: the live deck

`demo.html` is the deck used on stage. Open it in a browser while the worker runs; it talks to `http://127.0.0.1:4612` (override with `?api=`). Arrow keys move between slides and through the 8 beats of the story slide. `c` shows the presenter cue for the current slide.

The two LIVE slides read the worker in real time. "Run it, kill it" starts a run with the kill you pick and shows each step, its status and the PID of the process that ran it:

![LIVE slide: the same instance ID finished on a new worker. Step 3 shows interrupted on the first PID and retried, done on the second; 12 invites sent, 5 duplicates ignored](docs/img/run.png)

"Nobody gets two invites" lists every invite with Claude's reason, plus the duplicates counter:

![LIVE slide: 12 invites sent, 5 duplicates ignored, one card per guest with the reason Claude wrote](docs/img/invites.png)

Presenter notes on a phone (optional): `python3 presenter/sync.py` starts a small relay on `127.0.0.1:4613` (standard library only, in memory). The deck posts its current slide and cue there, and `notes.html` shows them with prev, next and start buttons. When the worker is down, the start button turns into "Restart worker", which calls `POST /worker/start`: it runs `app/run-worker.sh` and nothing else, never kills anything, and refuses if a worker already listens on `APP_PORT`. Demo scaffolding only, like `/crash/kill`.

## Community graph: Relate (by Neo4j), optional

On in `app/dev-doorman.yaml` (`DOORMAN_GRAPH: "1"` under `env`). Remove that line and the worker runs exactly as described above, without the graph.

- `app/graph.py` runs Relate in-process (`relate-db` 1.5.0) on `app/community.rl`. At start the worker seeds it from the fictional data: `(:Person {id, no_shows})-[:ATTENDED]->(:Event {id})` plus the upcoming event. Every write is a `MERGE` on a stable key, so seeding twice changes nothing.
- The agent only reads the graph: `review_history` takes `events_attended` and `no_shows` from it.
- Provenance is written by code, not by the model: when `send_invites` inserts a new invitation, it also runs `MERGE (p)-[:INVITED {idempotency_key}]->(e) SET run_id, reason`. A retry finds the same relationship.

![The community graph in 3D: 30 people, 7 past events, 74 ATTENDED relationships in gray and the 12 INVITED relationships of one run in orange, all pointing at the upcoming event](docs/img/graph.png)

### Read-only views: the graph and the timeline

```bash
cd app
uv run python graph_view.py      # http://127.0.0.1:4615 (GRAPH_VIEW_PORT to change it)
```

- `/?run_id=doorman-42`: the graph above. Drag to spin, scroll to zoom. INVITED edges light up as `send_invites` writes them.
- `/timeline?run_id=doorman-42`: the crash on the record (the image at the top). It puts Diagrid's workflow history, read with `diagrid workflow get`, next to the worker's own step log in `invites.db`.

Both default to the latest run and never write: the graph and `invites.db` are opened read-only. The timeline calls the Diagrid CLI with the project in `DIAGRID_PROJECT` (default `crewai-quickstart`; set `DIAGRID_PROJECT=doorman` if you created the project as in step 3) and the CLI found on `PATH` or in `DIAGRID_BIN`. Without the CLI it shows the worker's step log only.

## 4. Retries and duplicates

- After a kill in step 2, `review_history` is the activity that runs again. `get_waitlist` does not: its result was replayed from Diagrid's history.
- After a kill inside step 3, `send_invites` runs again with the same input, because the LLM turn that chose the guests was already recorded.
- Each invite is written with `Idempotency-Key = instance_id:person_id` using `INSERT OR IGNORE` (primary key in `invites.db`). On the retry, the 5 people already invited count as `duplicates_ignored`. Tested result: 12 sent, 5 duplicates ignored, nobody invited twice.

## 5. Evidence

All from the same run, `doorman-jr80sf`, killed after the 5th invite:

- Timeline with Diagrid's workflow history: [docs/img/timeline.png](docs/img/timeline.png). This is our own view built from `diagrid workflow get`, not a screenshot of the Catalyst console. It shows one `send_invites` task in Diagrid that stays open while no worker is alive and completes once on the new worker.
- Steps and PIDs before and after the crash: [docs/img/run.png](docs/img/run.png).
- Invites and duplicates: [docs/img/invites.png](docs/img/invites.png).
- INVITED provenance in the graph: [docs/img/graph.png](docs/img/graph.png).
- Video: TBD

## 6. Pre-existing code and credits

- Built on [`diagridio/catalyst-quickstarts`](https://github.com/diagridio/catalyst-quickstarts), CrewAI tab (`agents/crewai/crash_test.py`: the crash endpoints, self-kill and attach logic).
- Ideas from [`jpadams/durable-agents-starter-repo`](https://github.com/jpadams/durable-agents-starter-repo).
- Everything else was built today. All sample data is fictional (`@example.com` addresses).
