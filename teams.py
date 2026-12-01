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
APP_HOME = Path(os.environ.get("HERDR_APP_HOME", Path.home() / ".config/herdr-app"))
HOME = Path(os.environ.get("HERDR_TEAMS_HOME", APP_HOME / "data/herdr-teams"))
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
            "CREATE TABLE IF NOT EXISTS paused_teams (team TEXT PRIMARY KEY REFERENCES teams(id))",
            "CREATE TABLE IF NOT EXISTS intake (id INTEGER PRIMARY KEY CHECK(id=1), terminal TEXT)",
        ):
            db.execute(sql)
        workflow.init(db)
        yield db
        db.commit()
    finally:
        db.close()


def default_config():
    preferred = {"preferred":["glm-5.3-ioa","claude-sonnet-5.5","claude-opus-5.5"],
                 "economy":["deepseek-v4.1-flash"], "economyAtPercent":20}
    pools = {"codex-local": {"provider":"codex_app_server","windows":["eligible"],"max_concurrency":1,
             "source":{"type":"command","argv":[sys.executable,str(ROOT / "official_quota.py"),"codex"]}}}
    for name, provider in [("company","ioa_file"),("antigravity","official_query")]:
        pools[name] = {"provider":provider,"windows":["account"],"max_concurrency":1,
                       "source":{"type":"file","path":str(HOME / (name + "-quota.json"))}}
    routes = []
    def add(agent, model, pool, argv, priority, difficulties):
        routes.append({"name":agent+"-"+model,"agent":agent,"model":model,"pool":pool,
                       "argv":argv,"priority":priority,"roles":["*"],"difficulties":difficulties})
    for agent, argv in [("pi",["pi","--provider","tencent-intranet","--model","{model}"]),
                        ("codebuddy",["codebuddy","--model","{model}"])]:
        add(agent,"glm-5.3-ioa","company",argv,10,["low","medium"])
        add(agent,"claude-sonnet-5.5","company",argv,35,["high"])
        add(agent,"claude-opus-5.5","company",argv,40,["high"])
        add(agent,"deepseek-v4.1-flash","company",argv,10,["*"])
    add("codex","gpt-6.2-sol","codex-local",["codex","--no-daemon","-m","{model}"],30,["*"])
    add("antigravity","gemini-4-hydrogen-low","antigravity",
        ["agy","--mode","accept-edits","--model","{model}","-i"],25,["low","medium"])
    return {"intakeArgv":["codex","--no-daemon","-m","gpt-6.2-sol"],"projects":{},
            "defaults":{"modelPreferences":{"codex":{"preferred":["gpt-6.2-sol"]},
                        "pi":preferred,"codebuddy":preferred},"pools":pools,"routes":routes}}


def config():
    cfg = default_config()
    path = HOME / "config.json"
    if path.exists():
        custom = json.loads(path.read_text(encoding="utf-8-sig"))
        cfg = {**cfg, **custom, "defaults":{**cfg["defaults"], **custom.get("defaults",{})}}
    return cfg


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
            argv = config().get("intakeArgv", ["codex", "--no-daemon", "-m", "gpt-6.2-sol"])
            prompt = (f"You are the long-term intake assistant outside all teams. Use Python CLI {ROOT / 'teams.py'} "
                      "with operation and JSON argument. Start with snapshot and memory.list for scope intake. "
                      "Persist user decisions, goals and open commitments via memory.add. Create a team per delivery, "
                      "plan via workflow.apply, call team.run with teamId to start its scoped scheduler; coordinate via team.link. Read README.md, WORKFLOW.md "
                      "and DISPATCH.md alongside the CLI for payloads. Summarize every handoff to intake memory.")
            terminal = hc("run", "--bg", "--name", "teams-intake", "--cwd", p["cwd"], "--", *argv, prompt)["address"]
        db.execute("INSERT OR REPLACE INTO intake VALUES(1,?)", (terminal,))
        return {"terminal": terminal}


def run(op, p):
    if not isinstance(p,dict):
        raise ValueError("expected a JSON object")
    if op == "settings.defaults":
        return default_config()
    if op == "team.run":
        team = p["teamId"]
        with transaction() as db:
            row = db.execute("SELECT cwd FROM teams WHERE id=?", (team,)).fetchone()
            if not row or not db.execute("SELECT 1 FROM nodes WHERE team=? AND status IN ('ready','running')", (team,)).fetchone():
                raise ValueError("Apply a workflow with runnable nodes first")
            if db.execute("SELECT 1 FROM paused_teams WHERE team=?", (team,)).fetchone():
                raise ValueError("Resume the team before starting")
            name = "team-run-" + team[:23]
            try:
                existing = hc("get", name)
            except ValueError:
                existing = {}
            if existing.get("state") == "live":
                return {"terminal":existing["address"]}
            return hc("run","--bg","--no-parent","--name",name,"--cwd",row["cwd"],"--",sys.executable,
                      str(ROOT / "dispatch.py"),str(DB),team)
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
        if op in ("team.pause", "team.resume"):
            team = p["teamId"]
            if not db.execute("SELECT 1 FROM teams WHERE id=?", (team,)).fetchone():
                raise ValueError("unknown team")
            if op == "team.pause":
                db.execute("INSERT OR IGNORE INTO paused_teams VALUES(?)", (team,))
            else:
                db.execute("DELETE FROM paused_teams WHERE team=?", (team,))
            return {"paused":op == "team.pause"}
        if op == "team.link":
            team, upstream = p["teamId"], p["upstream"]
            if team == upstream or db.execute(
                "WITH RECURSIVE deps(id) AS (SELECT upstream FROM links WHERE team=? UNION SELECT l.upstream FROM links l JOIN deps ON l.team=deps.id) SELECT 1 FROM deps WHERE id=?",
                (upstream,team)).fetchone():
                raise ValueError("cyclic team dependency")
            if db.execute("SELECT 1 FROM nodes WHERE team=? AND attempt > 0", (team,)).fetchone():
                raise ValueError("add dependencies before first dispatch")
            db.execute("INSERT OR IGNORE INTO links VALUES(?,?)", (team,upstream))
            return {"teamId":team,"upstream":upstream}
        if op == "snapshot":
            teams = []
            for record in db.execute("SELECT id,title,project,cwd,revision FROM teams ORDER BY rowid DESC"):
                team = dict(record)
                team.update(workflow.handle(db,"workflow.get",{"teamId":team["id"]}))
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_attempts'").fetchone():
                    attempts = {r["node"]:dict(r) for r in db.execute(
                        "SELECT * FROM dispatch_attempts WHERE team=? ORDER BY attempt", (team["id"],))}
                    for node in team["nodes"]:
                        run_info = attempts.get(node["id"],{})
                        if run_info.get("attempt") == node["attempt"]:
                            node["route"] = {k:run_info[k] for k in ("agent","model","pool","reason","cwd") if k in run_info}
                team["paused"] = bool(db.execute("SELECT 1 FROM paused_teams WHERE team=?", (team["id"],)).fetchone())
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_waits'").fetchone():
                    waits = dict(db.execute("SELECT node,reason FROM dispatch_waits WHERE team=?", (team["id"],)))
                    for node in team["nodes"]:
                        if node["status"] == "ready":
                            node["waitingReason"] = waits.get(node["id"])
                team["upstream"] = [r[0] for r in db.execute("SELECT upstream FROM links WHERE team=?", (team["id"],))]
                teams.append(team)
            intake = db.execute("SELECT terminal FROM intake").fetchone()
            templates = {}
            warnings = []
            for folder in dict.fromkeys([ROOT / "templates", HOME / "templates"]):
                for path in sorted(folder.glob("*.json")):
                    try:
                        spec = json.loads(path.read_text(encoding="utf-8-sig"))
                    except (ValueError,OSError) as exc:
                        warnings.append(f"{path.name}: {exc}")
                        continue
                    if isinstance(spec,dict) and isinstance(spec.get("nodes"),list):
                        templates[path.name] = {"id":path.name,"label":spec.get("name",path.stem),"nodes":spec["nodes"]}
            return {"teams":teams,"templateWarnings":warnings,"templates":list(templates.values()),"intake":dict(intake) if intake else {}}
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
