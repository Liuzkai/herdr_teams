"""Reserve, launch and reconcile workers for the local Teams scheduler."""

import asyncio
from contextlib import closing, contextmanager
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
import uuid

import quotas
import workflow


_LABEL = "herdr-teams-attempt"
_UPSTREAM_PENDING = """
    SELECT 1 FROM links JOIN nodes AS upstream_node ON upstream_node.team = links.upstream
    WHERE links.team = {team} AND upstream_node.status != 'done'
"""


@contextmanager
def _transaction(database_path):
    with closing(sqlite3.connect(database_path, timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS dispatch_attempts (
                name TEXT PRIMARY KEY, team TEXT NOT NULL, node TEXT NOT NULL,
                attempt INTEGER NOT NULL, pool TEXT NOT NULL, agent TEXT NOT NULL,
                model TEXT NOT NULL, cwd TEXT NOT NULL, terminal TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                UNIQUE (team, node, attempt)
            )
        """)
        db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS dispatch_one_active_node
            ON dispatch_attempts(team, node) WHERE active = 1
        """)
        yield db


def _hc(*args):
    result = subprocess.run(
        ["hc", *args], capture_output=True, encoding="utf-8", timeout=90, check=True
    )
    return json.loads(result.stdout)


def _node(db, team, node):
    return db.execute("SELECT * FROM nodes WHERE team = ? AND id = ?", (team, node)).fetchone()


def _workspace(database_path, team, config, node, name):
    policy = node.get("workspace") or config.get("workspace", "shared")
    if policy not in ("shared", "worktree"):
        raise ValueError("workspace must be shared or worktree")
    if policy == "shared" and node["role"] != "independent" and not node.get("race"):
        return team["cwd"]
    destination = database_path.parent / "worktrees" / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["git", "-C", team["cwd"], "worktree", "add", "--detach", str(destination), "HEAD"],
        capture_output=True, encoding="utf-8", errors="replace", timeout=60,
    )
    if result.returncode:
        raise ValueError(f"could not create worktree: {result.stderr.strip()}")
    return str(destination)


def _prompt(database_path, team, node, run):
    report = {
        "teamId": run["team"], "nodeId": run["node"], "attempt": run["attempt"],
        "status": "done", "outputs": {}, "evidence": [],
    }
    script = Path(__file__).with_name("teams.py").resolve()
    return (
        f"Work only on the node below as its {node['role']} for {team['title']} "
        f"(project {team['project']}, workflow revision {team['revision']}).\n"
        f"Use only this workspace for changes: {run['cwd']}. "
        "Do not dispatch other nodes, start other agents, or push.\n"
        f"Node scope: {json.dumps(node, ensure_ascii=True)}\n"
        f"Report the outcome through python \"{script}\" node.report - with JSON on stdin. "
        f"Set HERDR_TEAMS_HOME to {database_path.parent} for the Teams database. "
        f"Use this JSON shape: {json.dumps(report)}. Keep teamId, nodeId and attempt fixed. "
        "Use failed if you could not complete the node. Fill in outputs and evidence "
        "with the result, checks and any commit SHA before ending the turn."
    )


def _result(run, status, **extra):
    return {
        "teamId": run["team"], "nodeId": run["node"], "attempt": run["attempt"],
        "status": status, "terminal": run["terminal"], "terminalName": run["name"],
        "pool": run["pool"], "agent": run["agent"], "model": run["model"], "cwd": run["cwd"],
        **extra,
    }


def _observe(run):
    registry = _hc("ls", "--all", "--json", "--label", f"{_LABEL}={run['name']}")
    return next((entry for entry in registry["terminals"] if entry["name"] == run["name"]), None)


def _reconcile(database_path, run, terminal, *, missing_confirmed=False):
    with _transaction(database_path) as db:
        current = db.execute("SELECT * FROM dispatch_attempts WHERE name = ?", (run["name"],)).fetchone()
        node = _node(db, run["team"], run["node"])
        same_attempt = node is not None and node["attempt"] == run["attempt"]
        if not current["active"]:
            return _result(current, node["status"] if same_attempt else "superseded")
        cancelled = not same_attempt or node["status"] in ("cancelled", "ready", "blocked")
        if terminal is None and not missing_confirmed:
            return _result(current, "unconfirmed")
        if terminal is not None:
            address = terminal["address"]
            if current["terminal"] != address:
                db.execute("UPDATE dispatch_attempts SET terminal = ? WHERE name = ?",
                           (address, run["name"]))
                current = dict(current, terminal=address)
            if (same_attempt and node["terminal"] != address
                    and node["status"] not in ("ready", "blocked")):
                db.execute("UPDATE nodes SET terminal = ? WHERE team = ? AND id = ? AND attempt = ?",
                           (address, run["team"], run["node"], run["attempt"]))
        if terminal is not None and terminal["state"] == "live":
            if not cancelled:
                if node["status"] != "running":
                    db.execute("UPDATE dispatch_attempts SET active = 0 WHERE name = ?", (run["name"],))
                first_message = terminal.get("first_message") or {}
                if first_message.get("sent") is False:
                    return _result(current, node["status"], error="Herdr did not confirm prompt delivery")
                return _result(current, node["status"])
        else:
            if same_attempt and node["status"] == "running":
                workflow.handle(db, "node.report", {
                    "teamId": run["team"], "nodeId": run["node"], "attempt": run["attempt"],
                    "status": "failed",
                    "evidence": ["Worker terminal ended without a report." if terminal
                                 else "Operator confirmed the worker terminal is missing."],
                })
                node = _node(db, run["team"], run["node"])
            db.execute("UPDATE dispatch_attempts SET active = 0 WHERE name = ?", (run["name"],))
            return _result(current, node["status"] if same_attempt else "superseded")

    # The terminal was identified by its unique attempt label before killing it.
    stopped = _hc("kill", "--json", current["terminal"])
    if stopped["state"] != "finished":
        return _result(current, "stopping")
    with _transaction(database_path) as db:
        db.execute("UPDATE dispatch_attempts SET active = 0 WHERE name = ?", (run["name"],))
    return _result(current, node["status"] if same_attempt else "superseded")


def _recover(database_path, run):
    try:
        return _reconcile(database_path, run, _observe(run))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        return _result(run, "unconfirmed", error=str(error))


def dispatch(database_path, payload):
    """Claim and launch one ready node, or recover the existing attempt."""
    database_path = Path(database_path).resolve()
    team_id, node_id = payload["teamId"], payload["nodeId"]
    abandon = payload.get("abandon")
    with _transaction(database_path) as db:
        team = db.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        node = _node(db, team_id, node_id)
        if team is None or node is None:
            raise ValueError("unknown team or node")
        run = db.execute("""
            SELECT * FROM dispatch_attempts WHERE team = ? AND node = ? AND active = 1
        """, (team_id, node_id)).fetchone()
        if run is None:
            if abandon is not None:
                raise ValueError("no active attempt to abandon")
            if db.execute(_UPSTREAM_PENDING.format(team="?"), (team_id,)).fetchone():
                raise ValueError("upstream teams have unfinished nodes")
            if node["status"] != "ready":
                raise ValueError(f"node is {node['status']}, expected ready")
            node = {**json.loads(node["spec"]), "id": node_id, "role": node["role"]}
            config = json.loads(team["config"])
            occupied = dict(db.execute("""
                SELECT pool, COUNT(*) FROM dispatch_attempts WHERE active = 1 GROUP BY pool
            """).fetchall())
            if "pools" in config:
                occupied = {pool: count for pool, count in occupied.items() if pool in config["pools"]}
            difficulty = payload.get("difficulty") or node.get("difficulty") or "medium"
            route = quotas.select_route(config, node["role"], difficulty, occupied)
            name = "teams-" + uuid.uuid4().hex[:26]
            cwd = _workspace(database_path, team, config, node, name)
            workflow.handle(db, "node.claim", {"teamId": team_id, "nodeId": node_id})
            claimed = _node(db, team_id, node_id)
            if claimed["status"] != "running":
                raise RuntimeError("node.claim did not leave the node running")
            run = {
                "name": name, "team": team_id, "node": node_id, "attempt": claimed["attempt"],
                "pool": route["pool"], "agent": route["agent"], "model": route["model"],
                "cwd": cwd, "terminal": None,
            }
            db.execute("""
                INSERT INTO dispatch_attempts (name, team, node, attempt, pool, agent, model, cwd)
                VALUES (:name, :team, :node, :attempt, :pool, :agent, :model, :cwd)
            """, run)
            prompt = _prompt(database_path, team, node, run)
        else:
            route = None

    if abandon is not None:
        if abandon != run["name"] or _observe(run) is not None:
            raise ValueError("abandon requires the exact name of a missing active terminal")
        return _reconcile(database_path, run, None, missing_confirmed=True)
    if route is None:
        return _recover(database_path, run)

    try:
        terminal = _hc("run", "--bg", "--json", "--no-parent", "--name", name, "--cwd", cwd,
                       "--label", f"{_LABEL}={name}", "--", *route["argv"], prompt)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return _recover(database_path, run)
    if not isinstance(terminal, dict) or not terminal.get("address"):
        return _recover(database_path, run)
    return _reconcile(database_path, run, dict(terminal, state=terminal.get("state", "live")))


def _tick(database_path, stopping):
    results = {"dispatched": [], "recovered": [], "errors": []}
    with _transaction(database_path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'nodes'").fetchone():
            return results
        active = db.execute("SELECT * FROM dispatch_attempts WHERE active = 1 ORDER BY rowid").fetchall()
    for run in active:
        if stopping.is_set():
            return results
        results["recovered"].append(_recover(database_path, run))
    with _transaction(database_path) as db:
        ready = db.execute(f"""
            SELECT team, id FROM nodes
            WHERE status = 'ready'
              AND NOT EXISTS ({_UPSTREAM_PENDING.format(team='nodes.team')})
              AND NOT EXISTS (
                  SELECT 1 FROM dispatch_attempts AS active
                  WHERE active.team = nodes.team AND active.node = nodes.id AND active.active = 1
              )
            ORDER BY team, id
        """).fetchall()
    for team, node in ready:
        if stopping.is_set():
            break
        payload = {"teamId": team, "nodeId": node}
        try:
            results["dispatched"].append(dispatch(database_path, payload))
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            results["errors"].append(dict(payload, error=str(error)))
    return results


async def _schedule(database_path, once, interval):
    previous_errors = None
    stopping = Event()
    try:
        while True:
            result = await asyncio.to_thread(_tick, database_path, stopping)
            if once:
                return result
            errors = result["errors"] + [
                run for run in result["recovered"] + result["dispatched"]
                if "error" in run or run["status"] == "unconfirmed"
            ]
            if errors and errors != previous_errors:
                print(json.dumps({"errors": errors}), file=sys.stderr, flush=True)
            previous_errors = errors
            await asyncio.sleep(interval)
    finally:
        stopping.set()


def scheduler(database_path, payload):
    """Run in the foreground until interrupted, or execute one scheduling pass."""
    once = payload.get("once", False)
    interval = payload.get("interval", 2)
    if not isinstance(once, bool):
        raise ValueError("once must be a boolean")
    if type(interval) not in (int, float) or not 0 < interval or not math.isfinite(interval):
        raise ValueError("interval must be a positive finite number")
    database_path = Path(database_path).resolve()
    database_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return asyncio.run(_schedule(database_path, once, interval))
    except KeyboardInterrupt:
        return {"stopped": True}
