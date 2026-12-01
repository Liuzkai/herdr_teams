"""Local Herdr Teams JSON command interface."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid
from contextlib import contextmanager
from graphlib import TopologicalSorter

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
            "CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, cwd TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS teams (id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), cwd TEXT NOT NULL, title TEXT NOT NULL, revision INTEGER DEFAULT 0, config TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS memories (seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, body TEXT NOT NULL, source TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS links (team TEXT REFERENCES teams(id), upstream TEXT REFERENCES teams(id), PRIMARY KEY(team, upstream))",
            "CREATE TABLE IF NOT EXISTS paused_teams (team TEXT PRIMARY KEY REFERENCES teams(id))",
            "CREATE TABLE IF NOT EXISTS intake (id INTEGER PRIMARY KEY CHECK(id=1), terminal TEXT)",
            "CREATE TABLE IF NOT EXISTS managers (team TEXT PRIMARY KEY REFERENCES teams(id), terminal TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS intake_settings (id INTEGER PRIMARY KEY CHECK(id=1), cwd TEXT NOT NULL)",
        ):
            db.execute(sql)
        # Retain old Space IDs so project memory and config overrides keep working.
        for row in db.execute("""
            SELECT project, cwd FROM teams
            WHERE rowid IN (SELECT MIN(rowid) FROM teams GROUP BY project)
            AND project NOT IN (SELECT id FROM projects)
        """).fetchall():
            db.execute("INSERT INTO projects VALUES (?, ?, ?)",
                       (row["project"], Path(row["cwd"]).name or row["cwd"], row["cwd"]))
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


def working_directory(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("A working folder is required")
    path = Path(value.strip()).expanduser().resolve(strict=True)
    if not path.is_dir():
        raise ValueError(f"Not a folder: {path}")
    return str(path)


def save_project(db, payload, project=None):
    cwd = working_directory(payload["cwd"])
    name = payload.get("name", "")
    if not isinstance(name, str):
        raise ValueError("Project name must be a string")
    name = name.strip() or Path(cwd).name or cwd
    key = os.path.normcase(os.path.normpath(cwd))
    if project is None or key != os.path.normcase(os.path.normpath(project["cwd"])):
        for existing in db.execute("SELECT name, cwd FROM projects"):
            if key == os.path.normcase(os.path.normpath(existing["cwd"])):
                raise ValueError(f"Folder is already registered as {existing['name']}")
    project_id = project["id"] if project else uuid.uuid4().hex
    db.execute("""INSERT INTO projects VALUES (?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET name=excluded.name, cwd=excluded.cwd""", (project_id, name, cwd))
    return {"id": project_id, "name": name, "cwd": cwd}


def intake_settings(db):
    row = db.execute("SELECT cwd FROM intake_settings WHERE id=1").fetchone()
    return {"intakeCwd": row["cwd"] if row else ""}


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
            cwd = intake_settings(db)["intakeCwd"] or p.get("cwd")
            if not cwd:
                raise ValueError("Set the public Intake folder in Teams Settings")
            argv = config().get("intakeArgv", ["codex", "--no-daemon", "-m", "gpt-6.2-sol"])
            script = ROOT / "teams.py"
            prompt = (f'You are the persistent Assistant for all teams. Use python "{script}" with a CLI operation '
                      "and JSON payload. Read memory.list for scope intake and snapshot on startup and after reports. "
                      "Capture user decisions, context, recurring lessons and concise periodic summaries via memory.add. "
                      "Create teams with team.create (project, cwd, title). Give the complete user brief to the leader "
                      "via orchestrator.start and orchestrator.message. Coordinate only with team leaders. "
                      "Archive results and report progress to the user.")
            terminal = hc("run", "--bg", "--name", "teams-intake", "--cwd", working_directory(cwd), "--", *argv, prompt)["address"]
        db.execute("INSERT OR REPLACE INTO intake VALUES(1,?)", (terminal,))
        return {"terminal": terminal}


def deliver_notice(scope=None):
    # Lease one pending batch across all open windows.
    with transaction() as db:
        notice = db.execute("""SELECT * FROM team_notices WHERE latest > delivered
            AND retry_after <= unixepoch() AND (? IS NULL OR scope=?)
            ORDER BY retry_after, latest LIMIT 1""", (scope, scope)).fetchone()
        if not notice:
            return False
        scope, seq = notice["scope"], notice["latest"]
        db.execute("UPDATE team_notices SET retry_after=unixepoch()+120 WHERE scope=?", (scope,))
    assistant = scope == "intake"
    name = "teams-intake" if assistant else "manager-" + scope[:24]
    try:
        current = hc("get", name)
        if current.get("state") != "live":
            return False
        instruction = ("Summarize new team reports, archive decisions and lessons, and update the user."
                       if assistant else "Review the node reports and workflow. Report progress or final results to the Assistant with orchestrator.report.")
        hc("send", "--json", "--if", "idle", current["address"],
           f"New reports through #{seq}. Read memory.list for scope {scope}. {instruction}")
    except (ValueError, OSError, subprocess.SubprocessError):
        return False
    with transaction() as db:
        db.execute("UPDATE team_notices SET delivered=MAX(delivered,?),retry_after=0 WHERE scope=?", (seq, scope))
    return True


def run(op, p):
    if not isinstance(p,dict):
        raise ValueError("expected a JSON object")
    if op == "settings.defaults":
        return default_config()
    if op in ("orchestrator.start", "orchestrator.message"):
        if op == "orchestrator.message" and (not isinstance(p.get("body"), str) or not p["body"].strip()):
            raise ValueError("A message is required")
        with transaction() as db:
            team = db.execute("SELECT * FROM teams WHERE id=?", (p["teamId"],)).fetchone()
            if team is None:
                raise ValueError("Unknown team")
            name = "manager-" + team["id"][:24]
            try:
                current = hc("get", name)
            except ValueError:
                current = {}
            if current.get("state") != "live":
                settings = config()
                argv = json.loads(team["config"]).get("orchestratorArgv") or settings["intakeArgv"]
                prompt = (f'You are the Orchestrator for team {team["id"]}. User brief: {team["title"]}. '
                          f'Use python "{ROOT / "teams.py"}" with operation and JSON payload. Read workflow.get '
                          'and memory.list for your team on startup. Own planning, dispatch and acceptance. '
                          'Use workflow.add with teamId, lane, template nodes, baseRevision and requestId to append a feature. Use workflow.apply to revise the graph. For each independent feature or '
                          'variant assign a distinct workflow lane string to its nodes and connect their dependsOn IDs. '
                          'Use the feature.json template or design a custom workflow. Run team.run to dispatch it. '
                          'Monitor your team to completion, verify PR Agent integration evidence, and send progress '
                          'and final results with orchestrator.report {teamId,body}, including direct user requests.')
                space = json.loads(team["config"]).get("spaceId")
                if not space:
                    space = "sp" + uuid.uuid5(uuid.NAMESPACE_URL, os.path.normcase(team["cwd"])).hex
                labels = ["--label", "herdr.space=" + space, "--label", "herdr.tab=tb" + team["id"]] if space else []
                current = hc("run", "--bg", "--no-parent", "--json", "--name", name, "--cwd", team["cwd"],
                             *labels, "--", *argv, prompt)
            address = current["address"]
            db.execute("INSERT OR REPLACE INTO managers VALUES (?,?)", (team["id"], address))
        if op == "orchestrator.message":
            hc("send", "--json", address, p["body"])
        return {"terminal": address}
    if op == "orchestrator.report":
        body = p["body"].strip()
        if not body:
            raise ValueError("Empty report")
        with transaction() as db:
            team = db.execute("SELECT title FROM teams WHERE id=?", (p["teamId"],)).fetchone()
            if not team:
                raise ValueError("Unknown team")
            source = "orchestrator/" + p["teamId"]
            workflow.queue_notice(db, "intake", body, source)
            db.execute("INSERT INTO memories(scope,body,source) VALUES(?,?,?)", (p["teamId"], body, source))
        return {"archived": True, "notified": deliver_notice("intake")}
    if op == "notices.tick":
        return {"notified": deliver_notice()}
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
        if op == "settings.get":
            return intake_settings(db)
        if op == "settings.update":
            cwd = p["intakeCwd"]
            cwd = working_directory(cwd) if cwd != "" else ""
            db.execute("""INSERT INTO intake_settings VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET cwd=excluded.cwd WHERE cwd != excluded.cwd""", (cwd,))
            return intake_settings(db)
        if op == "project.create":
            return save_project(db, p)
        if op == "project.update":
            project = db.execute("SELECT * FROM projects WHERE id=?", (p["projectId"],)).fetchone()
            if project is None:
                raise ValueError("Unknown project")
            return save_project(db, p, project)
        if op == "team.create":
            title = p.get("title")
            project_id = p["project"]
            if not isinstance(title, str) or not title.strip() or not isinstance(project_id, str) or not project_id.strip():
                raise ValueError("Project and team goal are required")
            project = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            if project is None and "cwd" not in p:
                raise ValueError("Unknown project. Create it before creating a team")
            cwd = working_directory(p["cwd"] if "cwd" in p else project["cwd"])
            if project is None:
                # Older clients provide a Space ID and an explicit working directory.
                db.execute("INSERT INTO projects VALUES (?, ?, ?)", (project_id, Path(cwd).name or cwd, cwd))
            team = uuid.uuid4().hex
            cfg = config()
            overrides = cfg.get("projects", {}).get(project_id, {})
            effective = {**cfg.get("defaults", {}), **overrides, **p.get("config", {})}
            branch = subprocess.run(["git", "-C", cwd, "symbolic-ref", "--short", "HEAD"],
                                    capture_output=True, encoding="utf-8", errors="replace", timeout=10)
            if branch.returncode == 0:
                effective["baseBranch"] = branch.stdout.strip()
            db.execute("INSERT INTO teams VALUES(?,?,?,?,0,?)",
                       (team, project_id, cwd, title.strip(), json.dumps(effective)))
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
            for record in db.execute("SELECT id,title,project,cwd,revision,config FROM teams ORDER BY rowid DESC"):
                team = dict(record)
                team["branch"] = json.loads(team.pop("config")).get("baseBranch")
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
                manager = db.execute("SELECT terminal FROM managers WHERE team=?", (team["id"],)).fetchone()
                team["manager"] = manager[0] if manager else None
                report = db.execute("SELECT body FROM memories WHERE scope=? AND source=? ORDER BY seq DESC LIMIT 1",
                                    (team["id"], "orchestrator/" + team["id"])).fetchone()
                team["report"] = report[0] if report else None
                nodes = team["nodes"]
                completed = sum(node["status"] == "done" for node in nodes)
                team["progressPercent"] = 100 * completed // len(nodes) if nodes else 0
                graph = TopologicalSorter({node["id"]: node.get("dependsOn", []) for node in nodes})
                graph.prepare()
                team["workflowStages"] = []
                while graph.is_active():
                    stage = graph.get_ready()
                    team["workflowStages"].append(list(stage))
                    graph.done(*stage)
                teams.append(team)
            intake = db.execute("SELECT terminal FROM intake").fetchone()
            projects = [dict(row) for row in db.execute("SELECT * FROM projects ORDER BY name COLLATE NOCASE, id")]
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
            return {"projects": projects, "teams": teams, "settings": intake_settings(db),
                    "templateWarnings": warnings, "templates": list(templates.values()), "intake": dict(intake) if intake else {}}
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
