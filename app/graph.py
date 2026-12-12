"""Community graph for Doorman, in Relate (by Neo4j). Only used when DOORMAN_GRAPH=1.

Model (all data fictional, seeded from data/waitlist.json and data/event.json):
  (:Person {id})-[:ATTENDED]->(:Event {id})      past community events, one per attendance
  (:Person {id, no_shows})                       no-show counter
  (:Event {id})                                  the upcoming event from event.json
  (:Person)-[:INVITED {idempotency_key, run_id, reason}]->(:Event)
                                                 provenance, written by send_invites only

Every write is a MERGE on a stable key (person id, event id, idempotency key), so seeding
twice or recording the same invitation twice changes nothing.

Relate runs in-process (package relate-db) and its handles are bound to the thread that
opened them. Dapr runs activities on worker threads, so each call opens a handle, uses it
and closes it, under one lock.
"""

import os
import threading
from pathlib import Path

import relate

HERE = Path(__file__).resolve().parent
GRAPH_PATH = Path(os.environ.get("DOORMAN_GRAPH_PATH", HERE / "community.rl"))
_lock = threading.Lock()


def enabled() -> bool:
    return os.environ.get("DOORMAN_GRAPH") == "1"


def _past_event_id(n: int) -> str:
    return f"community-past-{n:02d}"


def _run(cypher_rows: list, path=None, read_only: bool = False) -> list:
    """Run (cypher, params) pairs on one fresh handle; return the last result's rows."""
    with _lock:
        db = relate.Database(str(path or GRAPH_PATH), read_only=read_only)
        try:
            data = []
            for cypher, params in cypher_rows:
                data = db.execute(cypher, params or {}).data
            return data
        finally:
            db.close()


def seed(waitlist: list, event: dict, path=None) -> dict:
    """Load people, past attendance, no-shows and the upcoming event. Idempotent."""
    people = [
        {"id": p["id"], "name": p["name"], "company": p["company"], "role": p["role"],
         "no_shows": int(p["no_shows"]), "first_time": bool(p["first_time"])}
        for p in waitlist
    ]
    past = sorted({n for p in waitlist for n in range(1, int(p["events_attended"]) + 1)})
    attended = [
        {"pid": p["id"], "eid": _past_event_id(n)}
        for p in waitlist for n in range(1, int(p["events_attended"]) + 1)
    ]
    _run([
        ("MERGE (e:Event {id: $id}) SET e.title = $title, e.date = $date, e.capacity = $capacity, "
         "e.upcoming = true",
         {"id": event["event_id"], "title": event["title"], "date": event["date"],
          "capacity": int(event["capacity"])}),
        ("UNWIND $rows AS r MERGE (e:Event {id: r.id}) SET e.title = r.title, e.upcoming = false",
         {"rows": [{"id": _past_event_id(n), "title": f"Community meetup #{n}"} for n in past]}),
        ("UNWIND $rows AS r MERGE (p:Person {id: r.id}) SET p.name = r.name, p.company = r.company, "
         "p.role = r.role, p.no_shows = r.no_shows, p.first_time = r.first_time",
         {"rows": people}),
        ("UNWIND $rows AS r MATCH (p:Person {id: r.pid}), (e:Event {id: r.eid}) "
         "MERGE (p)-[:ATTENDED]->(e)",
         {"rows": attended}),
    ], path=path)
    return counts(path)


def counts(path=None) -> dict:
    """Node and relationship counts, for checks and the demo."""
    nodes = _run([("MATCH (n) UNWIND labels(n) AS l RETURN l AS label, count(*) AS n", None)],
                 path=path, read_only=True)
    rels = _run([("MATCH ()-[r]->() RETURN type(r) AS type, count(*) AS n", None)],
                path=path, read_only=True)
    return {
        "nodes": {r["label"]: r["n"] for r in nodes},
        "relationships": {r["type"]: r["n"] for r in rels},
    }


def history(person_ids: list, path=None) -> list:
    """events_attended (count of ATTENDED) and no_shows for each person, read from the graph."""
    rows = _run([(
        "MATCH (p:Person) WHERE p.id IN $ids "
        "OPTIONAL MATCH (p)-[:ATTENDED]->(e:Event) "
        "RETURN p.id AS id, count(e) AS events_attended, p.no_shows AS no_shows, "
        "p.first_time AS first_time",
        {"ids": list(person_ids)},
    )], path=path, read_only=True)
    by_id = {r["id"]: r for r in rows}
    return [
        {"id": pid, "events_attended": int(by_id[pid]["events_attended"]),
         "no_shows": int(by_id[pid]["no_shows"] or 0), "first_time": bool(by_id[pid]["first_time"])}
        for pid in person_ids if pid in by_id
    ]


def record_invite(person_id: str, event_id: str, idempotency_key: str, run_id: str,
                  reason: str, path=None) -> None:
    """Provenance: (p)-[:INVITED {idempotency_key}]->(e). A retry finds the same relationship."""
    _run([(
        "MERGE (p:Person {id: $pid}) MERGE (e:Event {id: $eid}) "
        "MERGE (p)-[r:INVITED {idempotency_key: $key}]->(e) "
        "SET r.run_id = $run_id, r.reason = $reason",
        {"pid": person_id, "eid": event_id, "key": idempotency_key, "run_id": run_id,
         "reason": reason},
    )], path=path)
