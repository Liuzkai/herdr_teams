"""Reserve, launch and reconcile workers for the local Teams scheduler."""

import asyncio
from contextlib import closing, contextmanager
import hashlib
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
    SELECT 1 FROM links WHERE links.team = {team} AND (
        NOT EXISTS (SELECT 1 FROM nodes WHERE team = links.upstream)
        OR EXISTS (SELECT 1 FROM nodes WHERE team = links.upstream AND status != 'done')
    )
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
                active INTEGER NOT NULL DEFAULT 1, reason TEXT, baseline TEXT,
                UNIQUE (team, node, attempt)
            )
        """)
        db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS dispatch_one_active_node
            ON dispatch_attempts(team, node) WHERE active = 1
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(dispatch_attempts)")}
        for column in ("reason", "baseline"):
            if column not in columns:
                db.execute(f"ALTER TABLE dispatch_attempts ADD COLUMN {column} TEXT")
        db.execute("""
            CREATE TABLE IF NOT EXISTS dispatch_baselines (
                team TEXT NOT NULL, race TEXT NOT NULL, baseline TEXT NOT NULL,
                PRIMARY KEY (team, race)
            )
        """)
        db.execute("CREATE TABLE IF NOT EXISTS paused_teams (team TEXT PRIMARY KEY REFERENCES teams(id))")
        db.execute("CREATE TABLE IF NOT EXISTS dispatch_waits (team TEXT, node TEXT, reason TEXT, PRIMARY KEY(team,node))")
        yield db


def _hc(*args):
    result = subprocess.run(
        ["hc", *args], capture_output=True, encoding="utf-8", timeout=90, check=True
    )
    return json.loads(result.stdout)


def _node(db, team, node):
    return db.execute("SELECT * FROM nodes WHERE team = ? AND id = ?", (team, node)).fetchone()


def _git(cwd, *args):
    result = subprocess.run(["git", "-C", cwd, *args], capture_output=True,
                            encoding="utf-8", errors="replace", timeout=60)
    if result.returncode:
        raise ValueError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _workspace(db, database_path, team, config, node, name):
    lane = node.get("lane")
    if lane and not node.get("race"):
        # A lane keeps its checkout across stages, retries and scheduler restarts.
        token = hashlib.sha256(json.dumps([team["id"], lane]).encode()).hexdigest()[:24]
        directory = database_path.parent / "worktrees" / token
        branch = "teams/" + token
        if db.execute("SELECT 1 FROM dispatch_attempts WHERE cwd=? AND active=1", (str(directory),)).fetchone():
            raise ValueError("Another agent is using this workflow worktree")
        prior = db.execute("SELECT baseline FROM dispatch_attempts WHERE team=? AND cwd=? ORDER BY rowid LIMIT 1",
                           (team["id"], str(directory))).fetchone()
        if directory.exists():
            registered = _git(team["cwd"], "worktree", "list", "--porcelain", "-z")
            roots = {Path(item[9:]) for item in registered.split("\0") if item.startswith("worktree ")}
            if directory.resolve() not in roots or _git(directory, "branch", "--show-current") != branch:
                raise ValueError("Workflow checkout no longer matches its registered worktree")
            return str(directory), prior[0] if prior else _git(directory, "rev-parse", "HEAD")
        if prior:
            raise ValueError("Workflow worktree is missing: " + str(directory))
        baseline = _git(team["cwd"], "rev-parse", "--verify", "HEAD")
        directory.parent.mkdir(parents=True, exist_ok=True)
        _git(team["cwd"], "worktree", "add", "-b", branch, str(directory), baseline)
        return str(directory), baseline
    policy = node.get("workspace") or config.get("workspace", "shared")
    if policy not in ("shared", "worktree"):
        raise ValueError("workspace must be shared or worktree")
    if policy == "shared" and node["role"] != "independent" and not node.get("race"):
        return team["cwd"], None
    if node.get("race"):
        race = json.dumps(["race", lane, node["race"]] if lane else ["race", node["race"]], sort_keys=True)
    elif node.get("workspace") == "worktree":
        race = json.dumps(["worktree", sorted(node.get("dependsOn", []))])
    else:
        race = None
    pinned = db.execute("SELECT baseline FROM dispatch_baselines WHERE team = ? AND race = ?",
                        (team["id"], race)).fetchone() if race else None
    baseline = pinned["baseline"] if pinned else _git(team["cwd"], "rev-parse", "--verify", "HEAD")
    destination = database_path.parent / "worktrees" / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    _git(team["cwd"], "worktree", "add", "--detach", str(destination), baseline)
    if race and not pinned:
        db.execute("INSERT INTO dispatch_baselines VALUES (?, ?, ?)", (team["id"], race, baseline))
    return str(destination), baseline


def _handoff(row):
    return {
        "nodeId": row["id"],
        "outputs": json.loads(row["outputs"]) if row["outputs"] is not None else None,
        "evidence": json.loads(row["evidence"]) if row["evidence"] is not None else None,
    }


def _prompt(db, database_path, team, node, run):
    dependencies = [_handoff(_node(db, team["id"], dependency)) for dependency in node.get("dependsOn", [])]
    upstream = []
    has_memory = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone()
    for linked in db.execute("""
        SELECT teams.id, teams.title FROM links JOIN teams ON teams.id = links.upstream
        WHERE links.team = ? ORDER BY teams.id
    """, (team["id"],)):
        reports = db.execute("SELECT id, outputs, evidence FROM nodes WHERE team = ? ORDER BY id", (linked["id"],))
        handoff = {"teamId": linked["id"], "title": linked["title"],
                   "reports": [_handoff(row) for row in reports]}
        if has_memory:
            handoff["memory"] = [dict(row) for row in db.execute(
                "SELECT body, source FROM memories WHERE scope = ? ORDER BY seq", (linked["id"],)
            )]
        upstream.append(handoff)
    report = {
        "teamId": run["team"], "nodeId": run["node"], "attempt": run["attempt"],
        "status": "done", "outputs": {}, "evidence": ["Describe a verification result."],
    }
    script = Path(__file__).with_name("teams.py").resolve()
    cli = f'python "{script}" node.report -'
    if database_path.name != "teams.sqlite3":
        bridge = (
            "import json,sys; from pathlib import Path; sys.path.insert(0,str(Path(sys.argv[1]).parent));"
            " import teams; teams.DB=Path(sys.argv[2]); teams.HOME=teams.DB.parent;"
            " print(json.dumps(teams.run(sys.argv[3],json.load(sys.stdin))))"
        )
        cli = f'python -c "{bridge}" "{script}" "{database_path}" node.report'
    planner = ""
    if node["role"] == "planner":
        planner = (
            f"You may use workflow.get and workflow.apply through the same Teams CLI for teamId "
            f"{json.dumps(team['id'])}. Read the current revision first and preserve claimed node definitions. "
        )
    integration = ""
    if node["role"] == "pr-agent":
        target = json.loads(team["config"]).get("targetBranch")
        integration = (f" Integration target: {target or 'the repository default branch, subject to the team brief'}. "
                       f"Review test evidence and the feature branch. Integrate verified commits into the "
                       f"agreed target in {team['cwd']} using the repository's merge process. Preserve existing "
                       "changes. Report blocked for conflicting changes or missing authorization. Report the merge SHA.")
    scope = {key: value for key, value in node.items() if key != "spec"}
    baseline = f" Workspace baseline commit: {run['baseline']}." if run["baseline"] else ""
    return (
        f"Work only on the node below as its {node['role']} for {team['title']} "
        f"(project {team['project']}, workflow revision {team['revision']}). "
        f"Your feature workspace is {run['cwd']}.{baseline} "
        "Do not dispatch other nodes, start other agents, or push.\n"
        f"{integration} {planner}Node scope: {json.dumps(scope, ensure_ascii=True)}\n"
        f"Dependency reports: {json.dumps(dependencies, ensure_ascii=True)}\n"
        f"Upstream team handoffs: {json.dumps(upstream, ensure_ascii=True)}\n"
        f'For Teams CLI calls set HERDR_TEAMS_HOME to "{database_path.parent}". '
        f'The exact database is "{database_path}". Report via {cli} with JSON on stdin. '
        f"Use this JSON shape: {json.dumps(report)}. Keep teamId, nodeId and attempt fixed. "
        "Use nonempty evidence for done and include outputs and any commit SHA. Use failed for an unsuccessful "
        "attempt. For progress, use status milestone with a milestone string or status blocked with a reason "
        "string. These progress reports keep the attempt running."
    )


def _result(run, status, **extra):
    return {
        "teamId": run["team"], "nodeId": run["node"], "attempt": run["attempt"],
        "status": status, "terminal": run["terminal"], "terminalName": run["name"],
        "pool": run["pool"], "agent": run["agent"], "model": run["model"], "cwd": run["cwd"],
        "reason": run["reason"], "baseline": run["baseline"],
        **extra,
    }


def _observe(run):
    registry = _hc("ls", "--all", "--json", "--label", f"{_LABEL}={run['name']}")
    return next((entry for entry in registry["terminals"] if entry["name"] == run["name"]), None)


def _reconcile(database_path, run, terminal, *, missing_reason=None):
    with _transaction(database_path) as db:
        current = db.execute("SELECT * FROM dispatch_attempts WHERE name = ?", (run["name"],)).fetchone()
        node = _node(db, run["team"], run["node"])
        same_attempt = node is not None and node["attempt"] == run["attempt"]
        if not current["active"]:
            return _result(current, node["status"] if same_attempt else "superseded")
        cancelled = not same_attempt or node["status"] in ("cancelled", "ready", "blocked")
        if terminal is None and missing_reason is None:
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
                    "evidence": [missing_reason or "Worker terminal ended without a report."],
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
            if db.execute("SELECT 1 FROM paused_teams WHERE team=?", (team_id,)).fetchone():
                raise ValueError("team paused")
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
            cwd, baseline = _workspace(db, database_path, team, config, node, name)
            workflow.handle(db, "node.claim", {"teamId": team_id, "nodeId": node_id})
            claimed = _node(db, team_id, node_id)
            if claimed["status"] != "running":
                raise RuntimeError("node.claim did not leave the node running")
            run = {
                "name": name, "team": team_id, "node": node_id, "attempt": claimed["attempt"],
                "pool": route["pool"], "agent": route["agent"], "model": route["model"],
                "cwd": cwd, "terminal": None, "reason": route.get("reason"), "baseline": baseline,
            }
            db.execute("""
                INSERT INTO dispatch_attempts (name, team, node, attempt, pool, agent, model, cwd, reason, baseline)
                VALUES (:name, :team, :node, :attempt, :pool, :agent, :model, :cwd, :reason, :baseline)
            """, run)
            parent = None
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='managers'").fetchone():
                manager = db.execute("SELECT terminal FROM managers WHERE team=?", (team_id,)).fetchone()
                if manager:
                    try:
                        if _hc("get", "--json", manager["terminal"]).get("state") == "live":
                            parent = manager["terminal"]
                    except (ValueError, OSError, subprocess.SubprocessError):
                        pass
            prompt = " ".join(_prompt(db, database_path, team, node, run).splitlines())
        else:
            route = None

    if abandon is not None:
        if abandon != run["name"] or _observe(run) is not None:
            raise ValueError("abandon requires the exact name of a missing active terminal")
        return _reconcile(database_path, run, None, missing_reason="Operator confirmed the worker terminal is missing.")
    if route is None:
        return _recover(database_path, run)

    try:
        parent_args = ["--parent", parent, "--outlive-parent"] if parent else ["--no-parent"]
        terminal = _hc("run", "--bg", "--json", *parent_args, "--name", name, "--cwd", cwd,
                       "--label", f"{_LABEL}={name}", "--", *route["argv"], prompt)
    except subprocess.CalledProcessError as error:
        try:
            kind = json.loads(error.stderr)["error"]["kind"]
        except (KeyError, TypeError, ValueError):
            kind = None
        if kind == "spawn_failed":
            return _reconcile(database_path, run, None,
                              missing_reason="Herdr could not start the worker process (spawn_failed).")
        return _recover(database_path, run)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return _recover(database_path, run)
    if not isinstance(terminal, dict) or not terminal.get("address"):
        return _recover(database_path, run)
    return _reconcile(database_path, run, dict(terminal, state=terminal.get("state", "live")))


def _tick(database_path, stopping, team_id=None):
    results = {"dispatched": [], "recovered": [], "errors": []}
    with _transaction(database_path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'nodes'").fetchone():
            return results
        active = db.execute("SELECT * FROM dispatch_attempts WHERE active = 1 AND (? IS NULL OR team=?) ORDER BY rowid", (team_id,team_id)).fetchall()
    for run in active:
        if stopping.is_set():
            return results
        results["recovered"].append(_recover(database_path, run))
    with _transaction(database_path) as db:
        ready = db.execute(f"""
            SELECT team, id FROM nodes
            WHERE status = 'ready' AND (? IS NULL OR team=?) AND team NOT IN (SELECT team FROM paused_teams)
              AND NOT EXISTS ({_UPSTREAM_PENDING.format(team='nodes.team')})
              AND NOT EXISTS (
                  SELECT 1 FROM dispatch_attempts AS active
                  WHERE active.team = nodes.team AND active.node = nodes.id AND active.active = 1
              )
            ORDER BY team, id
        """, (team_id,team_id)).fetchall()
    for team, node in ready:
        if stopping.is_set():
            break
        payload = {"teamId": team, "nodeId": node}
        try:
            results["dispatched"].append(dispatch(database_path, payload))
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            with _transaction(database_path) as db:
                db.execute("""INSERT INTO dispatch_waits VALUES(?,?,?) ON CONFLICT(team,node)
                              DO UPDATE SET reason=excluded.reason WHERE reason != excluded.reason""",
                           (team,node,str(error)))
            results["errors"].append(dict(payload, error=str(error)))
    return results


async def _schedule(database_path, once, interval, team_id):
    previous_errors = None
    stopping = Event()
    try:
        while True:
            result = await asyncio.to_thread(_tick, database_path, stopping, team_id)
            if once:
                return result
            if team_id is not None:
                with _transaction(database_path) as db:
                    active = db.execute("SELECT 1 FROM dispatch_attempts WHERE team=? AND active=1", (team_id,)).fetchone()
                    work = db.execute("SELECT 1 FROM nodes WHERE team=? AND status IN ('ready','running')", (team_id,)).fetchone()
                    if not active and not work:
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
        return asyncio.run(_schedule(database_path, once, interval, payload.get("teamId")))
    except KeyboardInterrupt:
        return {"stopped": True}


if __name__ == "__main__":
    database, team_id = sys.argv[1:]
    scheduler(database, {"teamId":team_id})
