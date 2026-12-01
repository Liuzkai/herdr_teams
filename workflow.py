"""SQLite workflow operations inside the caller's transaction."""

from collections import defaultdict
from graphlib import CycleError, TopologicalSorter
import json


_NODE_STATE = {"status", "attempt", "terminal", "outputs", "evidence", "progress", "history"}
_OPERATIONS = {
    "workflow.get", "workflow.add", "workflow.apply", "node.claim", "node.report",
    "node.retry", "node.cancel",
}


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS team_notices (
        scope TEXT PRIMARY KEY, latest INTEGER NOT NULL, delivered INTEGER NOT NULL DEFAULT 0,
        retry_after INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS nodes (
        team TEXT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
        id TEXT NOT NULL,
        role TEXT NOT NULL,
        status TEXT NOT NULL,
        attempt INTEGER NOT NULL DEFAULT 0,
        terminal TEXT,
        spec TEXT NOT NULL,
        outputs TEXT,
        evidence TEXT,
        PRIMARY KEY (team, id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS workflow_requests (
        team TEXT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
        id TEXT NOT NULL,
        payload TEXT NOT NULL,
        revision INTEGER NOT NULL,
        PRIMARY KEY (team, id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS node_attempts (
        team TEXT NOT NULL,
        node TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        progress TEXT NOT NULL DEFAULT '[]',
        result TEXT,
        PRIMARY KEY (team, node, attempt),
        FOREIGN KEY (team, node) REFERENCES nodes(team, id) ON DELETE CASCADE
    )""")


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _text(data, key):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _integer(data, key, minimum):
    value = data.get(key)
    if type(value) is not int or value < minimum:
        raise ValueError(f"{key} must be an integer >= {minimum}")
    return value


def _has_evidence(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(_has_evidence(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_evidence(item) for item in value)
    return value is not None


def _result(row):
    return {
        "status": row["status"],
        "attempt": row["attempt"],
        "terminal": row["terminal"],
        "outputs": json.loads(row["outputs"]) if row["outputs"] is not None else None,
        "evidence": json.loads(row["evidence"]) if row["evidence"] is not None else None,
    }


def _node(row, attempts):
    progress = []
    history = []
    for attempt in attempts:
        if attempt["result"] is not None:
            history.append({**json.loads(attempt["result"]), "progress": json.loads(attempt["progress"])})
        elif attempt["attempt"] == row["attempt"]:
            progress = json.loads(attempt["progress"])
    return {
        **json.loads(row["spec"]),
        "id": row["id"],
        "role": row["role"],
        **_result(row),
        "progress": progress,
        "history": history,
    }


def _graph(nodes):
    if not isinstance(nodes, list):
        raise ValueError("nodes must be an array")
    graph = {}
    for node in nodes:
        if not isinstance(node, dict) or _NODE_STATE.intersection(node):
            raise ValueError("nodes must be objects containing only definition fields")
        node_id = _text(node, "id")
        _text(node, "role")
        if "lane" in node:
            _text(node, "lane")
        if node_id in graph:
            raise ValueError(f"duplicate node: {node_id}")
        dependencies = node.get("dependsOn", [])
        if (not isinstance(dependencies, list)
                or any(not isinstance(dep, str) for dep in dependencies)
                or len(set(dependencies)) != len(dependencies)):
            raise ValueError(f"dependsOn must be an array of distinct node IDs: {node_id}")
        graph[node_id] = {**node, "dependsOn": sorted(dependencies)}

    for node_id, node in graph.items():
        for dep in node["dependsOn"]:
            if dep not in graph:
                raise ValueError(f"unknown dependency for {node_id}: {dep}")
    try:
        TopologicalSorter({key: node["dependsOn"] for key, node in graph.items()}).prepare()
    except CycleError as exc:
        raise ValueError("workflow contains a cycle") from exc
    return graph


def _status(dependencies, done):
    return "ready" if done.issuperset(dependencies) else "blocked"


def _refresh(db, team):
    rows = db.execute("SELECT id, spec, status FROM nodes WHERE team=?", (team,)).fetchall()
    done = {row["id"] for row in rows if row["status"] == "done"}
    for row in rows:
        if row["status"] in ("ready", "blocked"):
            status = _status(json.loads(row["spec"])["dependsOn"], done)
            if status != row["status"]:
                db.execute("UPDATE nodes SET status=? WHERE team=? AND id=?", (status, team, row["id"]))


def _apply(db, team, revision, payload, append=False):
    request_id = _text(payload, "requestId")
    base = _integer(payload, "baseRevision", 0)
    graph = _graph(payload.get("nodes"))
    signature = _json({"baseRevision": base, "nodes": graph})
    if append:
        lane = _text(payload, "lane").strip()
        if not graph:
            raise ValueError("A workflow needs at least one node")
        signature = _json({"append": lane, "baseRevision": base, "nodes": graph})
    previous = db.execute(
        "SELECT payload, revision FROM workflow_requests WHERE team=? AND id=?", (team, request_id)
    ).fetchone()
    if previous:
        if previous["payload"] != signature:
            raise ValueError("requestId already used for a different workflow edit")
        return {"revision": previous["revision"]}
    if base != revision:
        raise ValueError(f"workflow revision conflict: expected {revision}, got {base}")

    current = {row["id"]: row for row in db.execute(
        "SELECT id, attempt, spec FROM nodes WHERE team=?", (team,)
    )}
    if append:
        combined = {key: json.loads(row["spec"]) for key, row in current.items()}
        if any(node.get("lane") == lane for node in combined.values()):
            raise ValueError("A workflow already uses this name")
        for key, node in graph.items():
            node_id = lane + "/" + key
            if node_id in combined:
                raise ValueError("Node ID already exists: " + node_id)
            combined[node_id] = {**node, "id": node_id, "lane": lane,
                                 "dependsOn": [lane + "/" + dep for dep in node["dependsOn"]]}
        graph = combined
    specs = {node_id: _json(node) for node_id, node in graph.items()}
    for node_id, row in current.items():
        if row["attempt"] and specs.get(node_id) != row["spec"]:
            raise ValueError(f"claimed node is frozen: {node_id}")

    for node_id in current.keys() - graph.keys():
        db.execute("DELETE FROM nodes WHERE team=? AND id=?", (team, node_id))
    for node_id, spec in specs.items():
        if node_id not in current or current[node_id]["spec"] != spec:
            db.execute("""INSERT INTO nodes (team, id, role, status, spec) VALUES (?, ?, ?, 'blocked', ?)
                ON CONFLICT(team, id) DO UPDATE SET role=excluded.role, spec=excluded.spec""",
                (team, node_id, graph[node_id]["role"], spec))
    _refresh(db, team)
    revision += 1
    db.execute("UPDATE teams SET revision=? WHERE id=?", (revision, team))
    db.execute("INSERT INTO workflow_requests VALUES (?, ?, ?, ?)", (team, request_id, signature, revision))
    return {"revision": revision}


def _read_node(db, team, node_id):
    row = db.execute("SELECT * FROM nodes WHERE team=? AND id=?", (team, node_id)).fetchone()
    if row is None:
        raise ValueError(f"unknown node: {node_id}")
    return row


def _node_view(db, row):
    attempts = db.execute(
        "SELECT * FROM node_attempts WHERE team=? AND node=? ORDER BY attempt", (row["team"], row["id"])
    )
    return _node(row, attempts)


def queue_notice(db, scope, body, source):
    seq = db.execute("INSERT INTO memories(scope,body,source) VALUES(?,?,?)",
                     (scope, body, source)).lastrowid
    db.execute("""INSERT INTO team_notices(scope, latest) VALUES(?,?)
        ON CONFLICT(scope) DO UPDATE SET latest=excluded.latest""", (scope, seq))
    return seq


def _report(db, row, payload):
    outcome = payload.get("status")
    if outcome not in ("done", "failed", "milestone", "blocked"):
        raise ValueError("report status must be done, failed, milestone, or blocked")
    outputs = payload.get("outputs")
    evidence = payload.get("evidence")
    if outcome == "done" and (not isinstance(evidence, (str, list, dict)) or not _has_evidence(evidence)):
        raise ValueError("done requires nonempty evidence")

    team, node_id, attempt = row["team"], row["id"], row["attempt"]
    if outcome in ("done", "failed"):
        outputs, evidence = _json(outputs), _json(evidence)
        if (row["status"], row["outputs"], row["evidence"]) == (outcome, outputs, evidence):
            return
    if row["status"] != "running":
        raise ValueError(f"node is not running: {node_id}")

    if outcome in ("done", "failed"):
        db.execute("UPDATE nodes SET status=?, outputs=?, evidence=? WHERE team=? AND id=?",
                   (outcome, outputs, evidence, team, node_id))
        _refresh(db, team)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='memories'").fetchone():
            queue_notice(db, team, f"{node_id} attempt {attempt}: {outcome}. Evidence: {evidence}", "workflow")
    else:
        field = "milestone" if outcome == "milestone" else "reason"
        event = {"status": outcome, field: _text(payload, field), "outputs": outputs, "evidence": evidence}
        record = db.execute(
            "SELECT progress FROM node_attempts WHERE team=? AND node=? AND attempt=?", (team, node_id, attempt)
        ).fetchone()
        progress = json.loads(record["progress"]) if record else []
        if not progress or _json(progress[-1]) != _json(event):
            progress.append(event)
            db.execute("""INSERT INTO node_attempts (team, node, attempt, progress) VALUES (?, ?, ?, ?)
                ON CONFLICT(team, node, attempt) DO UPDATE SET progress=excluded.progress""",
                (team, node_id, attempt, _json(progress)))


def _change_node(db, op, team, payload):
    node_id = _text(payload, "nodeId")
    row = _read_node(db, team, node_id)
    status = row["status"]
    if op == "node.report" or (op in ("node.retry", "node.cancel") and "attempt" in payload):
        minimum = 1 if op == "node.report" else 0
        if _integer(payload, "attempt", minimum) != row["attempt"]:
            raise ValueError(f"stale node attempt: {node_id}")

    if op == "node.claim":
        if status != "ready":
            raise ValueError(f"node is not ready: {node_id}")
        db.execute("UPDATE nodes SET status='running', attempt=attempt+1 WHERE team=? AND id=?",
                   (team, node_id))
    elif op == "node.report":
        _report(db, row, payload)
    elif op == "node.retry":
        if status not in ("failed", "cancelled"):
            raise ValueError(f"node is not failed or cancelled: {node_id}")
        if row["attempt"]:
            db.execute("""INSERT INTO node_attempts (team, node, attempt, result) VALUES (?, ?, ?, ?)
                ON CONFLICT(team, node, attempt) DO UPDATE SET result=excluded.result""",
                (team, node_id, row["attempt"], _json(_result(row))))
        db.execute("""UPDATE nodes SET status='blocked', terminal=NULL, outputs=NULL, evidence=NULL
                      WHERE team=? AND id=?""", (team, node_id))
        _refresh(db, team)
    else:
        if status == "cancelled":
            return _node_view(db, row)
        if status not in ("ready", "blocked", "running"):
            raise ValueError(f"node cannot be cancelled: {node_id}")
        db.execute("UPDATE nodes SET status='cancelled' WHERE team=? AND id=?", (team, node_id))
    return _node_view(db, _read_node(db, team, node_id))


def handle(db, op, payload):
    if not isinstance(op, str) or op not in _OPERATIONS:
        raise ValueError(f"unknown workflow operation: {op}")
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    team = _text(payload, "teamId")
    record = db.execute("SELECT revision FROM teams WHERE id=?", (team,)).fetchone()
    if record is None:
        raise ValueError(f"unknown team: {team}")
    revision = record["revision"]
    if op == "workflow.get":
        attempts = defaultdict(list)
        for attempt in db.execute("SELECT * FROM node_attempts WHERE team=? ORDER BY node, attempt", (team,)):
            attempts[attempt["node"]].append(attempt)
        rows = db.execute("SELECT * FROM nodes WHERE team=? ORDER BY id", (team,))
        return {"revision": revision, "nodes": [_node(row, attempts[row["id"]]) for row in rows]}

    db.execute("SAVEPOINT workflow_operation")
    try:
        if op in ("workflow.apply", "workflow.add"):
            result = _apply(db, team, revision, payload, append=op == "workflow.add")
        else:
            result = _change_node(db, op, team, payload)
    except Exception:
        db.execute("ROLLBACK TO workflow_operation")
        raise
    finally:
        db.execute("RELEASE workflow_operation")
    return result
