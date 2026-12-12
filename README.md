# Doorman: a waitlist agent that won't quit

Built at the Durable Agents Hack Day (HackerSquad, AWS Builder Loft SF, Dec 11 2026).

## 1. Problem and result

AI meetup organizers get hundreds of people on every waitlist. Approving them by hand takes hours.

Doorman is a CrewAI agent with Claude as its brain, running as a durable workflow on Diagrid. It:

1. Reads the waitlist and the event rules (`app/data/`).
2. Reviews the community history of the strongest candidates.
3. Invites exactly `capacity` people (12), each with a one-sentence reason written by Claude.

You can kill the worker at any point. Restart it with the same app ID and the same run (same instance ID) finishes. Nobody gets two invitations.

Expected output: 12 invitations in `invites.db`, each with a reason, plus a short summary from Claude.

## 2. Diagrid integration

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

## Community graph: Relate (by Neo4j), optional

On in `app/dev-doorman.yaml` (`DOORMAN_GRAPH: "1"` under `env`). Remove that line and the worker runs exactly as described above, without the graph.

- `app/graph.py` runs Relate in-process (`relate-db` 1.5.0) on `app/community.rl`. At start the worker seeds it from the fictional data: `(:Person {id, no_shows})-[:ATTENDED]->(:Event {id})` plus the upcoming event. Every write is a `MERGE` on a stable key, so seeding twice changes nothing.
- The agent only reads the graph: `review_history` takes `events_attended` and `no_shows` from it.
- Provenance is written by code, not by the model: when `send_invites` inserts a new invitation, it also runs `MERGE (p)-[:INVITED {idempotency_key}]->(e) SET run_id, reason`. A retry finds the same relationship.

## 4. Retries and duplicates

- After a kill in step 2, `review_history` is the activity that runs again. `get_waitlist` does not: its result was replayed from Diagrid's history.
- After a kill inside step 3, `send_invites` runs again with the same input, because the LLM turn that chose the guests was already recorded.
- Each invite is written with `Idempotency-Key = instance_id:person_id` using `INSERT OR IGNORE` (primary key in `invites.db`). On the retry, the 5 people already invited count as `duplicates_ignored`. Tested result: 12 sent, 5 duplicates ignored, nobody invited twice.

## 5. Evidence

- Video: TBD
- Run history screenshot: TBD

## 6. Pre-existing code and credits

- Built on [`diagridio/catalyst-quickstarts`](https://github.com/diagridio/catalyst-quickstarts), CrewAI tab (`agents/crewai/crash_test.py`: the crash endpoints, self-kill and attach logic).
- Ideas from [`jpadams/durable-agents-starter-repo`](https://github.com/jpadams/durable-agents-starter-repo).
- Everything else was built today. All sample data is fictional (`@example.com` addresses).
