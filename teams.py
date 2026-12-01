"""Local Herdr Teams JSON command interface."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid
from contextlib import contextmanager

import workflow

ROOT = Path(__file__).resolve().parent
HOME = Path(os.environ.get("HERDR_TEAMS_HOME", Path.home() / ".config/herdr-teams"))
DB = HOME / "teams.sqlite3"


@contextmanager
def transaction():
    HOME.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        for sql in (
            "CREATE TABLE IF NOT EXISTS teams (id TEXT PRIMARY KEY, project TEXT NOT NULL, cwd TEXT NOT NULL, title TEXT NOT NULL, revision INTEGER DEFAULT 0, config TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS memories (seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, body TEXT NOT NULL, source TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS links (team TEXT REFERENCES teams(id), upstream TEXT REFERENCES teams(id), PRIMARY KEY(team, upstream))",
            "CREATE TABLE IF NOT EXISTS intake (id INTEGER PRIMARY KEY CHECK(id=1), terminal TEXT)",
        ):
            db.execute(sql)
        workflow.init(db)
        yield db
        db.commit()
    finally:
        db.close()


def config():
    path = HOME / "config.json"
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def hc(*args):
    result = subprocess.run(["hc", *args], capture_output=True, text=True, encoding="utf-8", timeout=45)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "Herdr Core request failed")
    return json.loads(result.stdout)


def start_intake(p):
    # Serialize launches across open Herdr windows; use a stable hc name for crash recovery.
    with transaction() as db:
        try:
            current = hc("get", "teams-intake")
        except ValueError:
            current = {}
        if current.get("state") == "live":
            terminal = current["address"]
        else:
            argv = config().get("intakeArgv", ["codex", "--no-daemon"])
            prompt = (f"You are the long-term intake assistant outside all teams. Use Python CLI {ROOT / 'teams.py'} "
                      "with operation and JSON argument. Start with snapshot and memory.list for scope intake. "
                      "Persist user decisions, goals and open commitments via memory.add. Create a team per delivery, "
                      "plan via workflow.apply, coordinate using team.link and dispatch. Read README.md, WORKFLOW.md "
                      "and DISPATCH.md alongside the CLI for payloads. Summarize every handoff to intake memory.")
            terminal = hc("run", "--bg", "--name", "teams-intake", "--cwd", p["cwd"], "--", *argv, prompt)["address"]
        db.execute("INSERT OR REPLACE INTO intake VALUES(1,?)", (terminal,))
        return {"terminal": terminal}


def run(op, p):
    if op == "intake.start":
        return start_intake(p)
    if op == "dispatch":
        import dispatch
        with transaction():
            pass
        return dispatch.dispatch(str(DB), p)
    if op == "scheduler":
        import dispatch
        return dispatch.scheduler(str(DB), p)
    with transaction() as db:
        if op == "team.create":
            title = p["title"].strip()
            cwd = Path(p["cwd"]).resolve(strict=True)
            if not cwd.is_dir() or not title or not p["project"]:
                raise ValueError("project, title and working directory required")
            team = uuid.uuid4().hex
            cfg = config()
            project = cfg.get("projects", {}).get(p["project"], {})
            effective = {**cfg.get("defaults", {}), **project, **p.get("config", {})}
            db.execute("INSERT INTO teams VALUES(?,?,?,?,0,?)",
                       (team, p["project"], str(cwd), title, json.dumps(effective)))
            template = p.get("template", effective.get("template"))
            if template:
                if not isinstance(template, str) or Path(template).name != template or not template.endswith(".json"):
                    raise ValueError("template must be a JSON filename")
                path = HOME / "templates" / template
                if not path.exists():
                    path = ROOT / "templates" / template
                spec = json.loads(path.read_text(encoding="utf-8-sig"))
                workflow.handle(db, "workflow.apply", {"teamId":team,"requestId":team,"baseRevision":0,"nodes":spec["nodes"]})
            return {"id":team}
        if op == "team.link":
            team, upstream = p["teamId"], p["upstream"]
            if team == upstream or db.execute(
                "WITH RECURSIVE deps(id) AS (SELECT upstream FROM links WHERE team=? UNION SELECT l.upstream FROM links l JOIN deps ON l.team=deps.id) SELECT 1 FROM deps WHERE id=?",
                (upstream,team)).fetchone():
                raise ValueError("cyclic team dependency")
            if db.execute("SELECT 1 FROM nodes WHERE team=? AND attempt IS NOT NULL AND attempt != 0 AND attempt != ''", (team,)).fetchone():
                raise ValueError("add dependencies before first dispatch")
            db.execute("INSERT OR IGNORE INTO links VALUES(?,?)", (team,upstream))
            return {"teamId":team,"upstream":upstream}
        if op == "snapshot":
            teams = []
            for record in db.execute("SELECT id,title,project,cwd,revision FROM teams ORDER BY rowid DESC"):
                team = dict(record)
                team.update(workflow.handle(db,"workflow.get",{"teamId":team["id"]}))
                team["upstream"] = [r[0] for r in db.execute("SELECT upstream FROM links WHERE team=?", (team["id"],))]
                teams.append(team)
            intake = db.execute("SELECT terminal FROM intake").fetchone()
            return {"teams":teams,"intake":dict(intake) if intake else {}}
        if op == "memory.add":
            body = p["body"].strip()
            if not body:
                raise ValueError("empty memory")
            row = db.execute("INSERT INTO memories(scope,body,source) VALUES(?,?,?)",
                             (p.get("scope","intake"),body,p.get("source","conversation")))
            return {"seq":row.lastrowid}
        if op == "memory.list":
            return [dict(r) for r in db.execute("SELECT * FROM memories WHERE scope=? ORDER BY seq", (p.get("scope","intake"),))]
        return workflow.handle(db,op,p)


if __name__ == "__main__":
    try:
        op = sys.argv[1]
        data = sys.argv[2] if len(sys.argv)>2 else "{}"
        result = run(op,json.loads(sys.stdin.read() if data == "-" else data))
        print(json.dumps(result,ensure_ascii=True))
    except (KeyError, IndexError, OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(json.dumps({"error":str(exc)}),file=sys.stderr)
        sys.exit(1)
