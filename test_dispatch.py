"""Dispatch integration tests. Herdr Core is the only mocked service."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

import dispatch
import workflow


class DispatchTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.database = self.root / "teams.sqlite3"
        self.cwd = self.root / "repo"
        self.cwd.mkdir()
        snapshot = self.root / "quota.json"
        snapshot.write_text(json.dumps({
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "windows": {"daily": {"remaining": 10}},
        }), encoding="utf-8")
        self.config = {
            "pools": {"main": {
                "provider": "official_query", "windows": ["daily"], "max_concurrency": 1,
                "source": {"type": "file", "path": str(snapshot)},
            }},
            "routes": [{
                "name": "high", "pool": "main", "agent": "fake", "model": "large",
                "argv": ["fake", "--model", "{model}"], "roles": ["*"],
                "difficulties": ["high"], "priority": 1,
            }, {
                "name": "standard", "pool": "main", "agent": "fake", "model": "small",
                "argv": ["fake", "--model", "{model}"], "roles": ["*"], "difficulties": ["*"],
            }],
        }
        with dispatch._transaction(self.database) as db:
            db.execute("""CREATE TABLE teams (
                id TEXT PRIMARY KEY, cwd TEXT, project TEXT, config TEXT, title TEXT, revision INTEGER
            )""")
            db.execute("CREATE TABLE links (team TEXT, upstream TEXT, PRIMARY KEY(team, upstream))")
            db.execute("CREATE TABLE memories (seq INTEGER PRIMARY KEY, scope TEXT, body TEXT, source TEXT)")
            workflow.init(db)
        self.terminals = {}
        self.launches = []
        hc_patch = patch.object(dispatch, "_hc", side_effect=self.herdr)
        self.hc = hc_patch.start()
        self.addCleanup(hc_patch.stop)

    def herdr(self, *args):
        if args[0] == "run":
            name = args[args.index("--name") + 1]
            self.assertEqual(args[args.index("--label") + 1], f"herdr-teams-attempt={name}")
            self.launches.append(args)
            terminal = {"name": name, "address": f"t{len(self.launches)}", "state": "live"}
            self.terminals[name] = terminal
            return dict(terminal)
        if args[0] == "ls":
            name = args[-1].split("=", 1)[1]
            return {"terminals": [dict(self.terminals[name])] if name in self.terminals else []}
        if args[0] == "kill":
            terminal = next(item for item in self.terminals.values() if item["address"] == args[-1])
            terminal["state"] = "finished"
            return dict(terminal)
        self.fail(f"unexpected hc call: {args}")

    def team(self, team, *nodes):
        with dispatch._transaction(self.database) as db:
            db.execute("INSERT INTO teams VALUES (?, ?, ?, ?, ?, 0)",
                       (team, str(self.cwd), "project", json.dumps(self.config), f"Team {team}"))
            workflow.handle(db, "workflow.apply", {
                "teamId": team, "requestId": "plan", "baseRevision": 0, "nodes": list(nodes),
            })

    def workflow(self, op, team, node, **extra):
        with dispatch._transaction(self.database) as db:
            return workflow.handle(db, op, {"teamId": team, "nodeId": node, **extra})

    def node(self, team, node):
        with dispatch._transaction(self.database) as db:
            nodes = workflow.handle(db, "workflow.get", {"teamId": team})["nodes"]
        return next(entry for entry in nodes if entry["id"] == node)

    def dispatch(self, team, node, **extra):
        return dispatch.dispatch(self.database, {"teamId": team, "nodeId": node, **extra})

    def test_team_scheduler_leaves_other_teams_queued(self):
        for team in ("one","two"):
            self.team(team, {"id":"first","role":"worker"})
        tick = dispatch.scheduler(self.database, {"teamId":"two","once":True})
        self.assertEqual(["two"], [r["teamId"] for r in tick["dispatched"]])
        self.assertEqual("ready", self.node("one","first")["status"])

    def tick(self):
        return dispatch.scheduler(self.database, {"once": True})

    def test_scheduler_waits_for_all_upstream_nodes_and_local_dependencies(self):
        self.team("up", {"id": "first", "role": "worker", "difficulty": "high", "task": "first task"},
                  {"id": "second", "role": "worker", "dependsOn": ["first"]})
        self.team("down", {"id": "third", "role": "worker"})
        with dispatch._transaction(self.database) as db:
            db.execute("INSERT INTO links VALUES ('down', 'up')")
            db.execute("INSERT INTO memories(scope, body, source) VALUES ('up', 'upstream handoff', 'test')")
        with self.assertRaisesRegex(ValueError, "upstream"):
            self.dispatch("down", "third")
        first, = self.tick()["dispatched"]
        self.assertEqual((first["nodeId"], first["model"], first["attempt"]), ("first", "large", 1))
        self.assertIn("selected high", first["reason"])
        self.assertEqual(self.node("up", "first")["terminal"], first["terminal"])
        self.assertEqual(self.launches[0][-4:-1], ("fake", "--model", "large"))
        prompt = self.launches[0][-1]
        for fragment in ('first task', 'node.report -', '"teamId": "up"', '"attempt": 1', str(self.database)):
            self.assertIn(fragment, prompt)
        self.assertEqual(prompt.splitlines(), [prompt])
        self.assertNotIn('"spec":', prompt)
        self.assertNotIn('"id": "second"', prompt)
        self.workflow("node.report", "up", "first", attempt=1, status="done",
                      outputs={"artifact": "first output"}, evidence=["first check passed"])
        second, = self.tick()["dispatched"]
        self.assertEqual(second["nodeId"], "second")
        self.assertIn('"artifact": "first output"', self.launches[1][-1])
        self.assertIn('"evidence": ["first check passed"]', self.launches[1][-1])
        self.assertEqual(self.tick()["dispatched"], [])
        self.workflow("node.report", "up", "second", attempt=1, status="done",
                      outputs={"artifact": "second output"}, evidence=["second check passed"])
        third, = self.tick()["dispatched"]
        self.assertEqual((third["teamId"], third["nodeId"]), ("down", "third"))
        for fragment in ("Upstream team handoffs", "upstream handoff", "first output",
                         "second output", "second check passed"):
            self.assertIn(fragment, self.launches[2][-1])

    def test_empty_upstream_blocks_manual_and_scheduler_dispatch(self):
        self.team("up")
        self.team("down", {"id": "work", "role": "worker"})
        with dispatch._transaction(self.database) as db:
            db.execute("INSERT INTO links VALUES ('down', 'up')")
        with self.assertRaisesRegex(ValueError, "upstream"):
            self.dispatch("down", "work")
        self.assertEqual(self.tick()["dispatched"], [])

    def test_only_planner_prompt_permits_workflow_apply(self):
        self.config["pools"]["main"]["max_concurrency"] = 2
        self.team("a", {"id": "plan", "role": "planner"}, {"id": "work", "role": "worker"})
        self.dispatch("a", "plan")
        self.dispatch("a", "work")
        self.assertIn('workflow.apply through the same Teams CLI for teamId "a"', self.launches[0][-1])
        self.assertNotIn("workflow.apply", self.launches[1][-1])

    def test_launch_race_reserves_pool_and_claim_before_hc(self):
        self.team("a", {"id": "one", "role": "worker"})
        self.team("b", {"id": "two", "role": "worker"})
        entered, resume = Event(), Event()

        def slow_herdr(*args):
            if args[0] == "run":
                entered.set()
                if not resume.wait(5):
                    raise AssertionError("launch did not resume")
            return self.herdr(*args)

        self.hc.side_effect = slow_herdr
        with ThreadPoolExecutor(max_workers=1) as executor:
            launch = executor.submit(self.dispatch, "a", "one")
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.node("a", "one")["status"], "running")
                self.assertEqual(self.dispatch("a", "one")["status"], "unconfirmed")
                with self.assertRaisesRegex(ValueError, "concurrency full"):
                    self.dispatch("b", "two")
                self.assertEqual(self.node("b", "two")["attempt"], 0)
            finally:
                resume.set()
            self.assertEqual(launch.result(timeout=5)["terminal"], "t1")
        self.assertEqual(len(self.launches), 1)

    def test_lost_confirmation_is_recovered_by_attempt_label(self):
        self.team("a", {"id": "one", "role": "worker"})
        visible = False

        def lost_confirmation(*args):
            if args[0] == "run":
                self.herdr(*args)
                raise subprocess.TimeoutExpired("hc", 90)
            return self.herdr(*args) if visible else {"terminals": []}

        self.hc.side_effect = lost_confirmation
        first = self.dispatch("a", "one")
        self.assertEqual(first["status"], "unconfirmed")
        self.assertEqual(self.dispatch("a", "one")["terminalName"], first["terminalName"])
        visible = True
        recovered, = self.tick()["recovered"]
        self.assertEqual(recovered["terminal"], "t1")
        self.assertEqual(self.node("a", "one")["terminal"], "t1")
        self.assertEqual(len(self.launches), 1)

    def test_structured_spawn_failure_fails_node_and_releases_pool(self):
        self.team("a", {"id": "one", "role": "worker"}, {"id": "two", "role": "worker"})
        self.hc.side_effect = subprocess.CalledProcessError(
            1, "hc", stderr=json.dumps({"error": {"kind": "spawn_failed"}})
        )
        self.assertEqual(self.dispatch("a", "one")["status"], "failed")
        self.assertEqual(self.hc.call_count, 1)
        self.assertIn("spawn_failed", self.node("a", "one")["evidence"][0])
        self.hc.side_effect = self.herdr
        self.assertEqual(self.dispatch("a", "two")["status"], "running")

    def test_missing_attempt_requires_explicit_abandon_before_retry(self):
        self.team("a", {"id": "one", "role": "worker"})

        def missing(*args):
            if args[0] == "run":
                raise OSError("transport unavailable")
            return self.herdr(*args)

        self.hc.side_effect = missing
        first = self.dispatch("a", "one")
        self.assertEqual(first["status"], "unconfirmed")
        with self.assertRaisesRegex(ValueError, "exact name"):
            self.dispatch("a", "one", abandon="wrong")
        self.assertEqual(self.dispatch("a", "one", abandon=first["terminalName"])["status"], "failed")
        self.workflow("node.retry", "a", "one", attempt=1)
        self.hc.side_effect = self.herdr
        self.assertEqual(self.dispatch("a", "one")["attempt"], 2)
        with self.assertRaisesRegex(ValueError, "active terminal"):
            self.dispatch("a", "one", abandon=next(iter(self.terminals)))

    def test_cancel_and_retry_during_launch_kills_only_old_attempt(self):
        self.team("a", {"id": "one", "role": "worker"})

        def cancel_during_launch(*args):
            if args[0] == "run":
                self.workflow("node.cancel", "a", "one", attempt=1)
                self.workflow("node.retry", "a", "one", attempt=1)
            return self.herdr(*args)

        self.hc.side_effect = cancel_during_launch
        old = self.dispatch("a", "one")
        self.assertEqual(self.terminals[old["terminalName"]]["state"], "finished")
        self.assertIsNone(self.node("a", "one")["terminal"])
        self.hc.side_effect = self.herdr
        new, = self.tick()["dispatched"]
        self.assertEqual(new["attempt"], 2)
        self.assertEqual(self.terminals[new["terminalName"]]["state"], "live")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.workflow("node.report", "a", "one", attempt=1, status="done", evidence=["old check"])

    def test_progress_reports_keep_the_attempt_and_pool_active(self):
        self.team("a", {"id": "one", "role": "worker"}, {"id": "two", "role": "worker"})
        run = self.dispatch("a", "one")
        prompt = self.launches[0][-1]
        self.assertIn("status milestone with a milestone string", prompt)
        self.assertIn("status blocked with a reason", prompt)
        for progress in ({"status": "milestone", "milestone": "built"},
                         {"status": "blocked", "reason": "waiting for input"}):
            self.workflow("node.report", "a", "one", attempt=run["attempt"], **progress)
            result = self.tick()
            self.assertEqual(result["recovered"][0]["status"], "running")
            self.assertIn("concurrency full", result["errors"][0]["error"])

    def test_finished_without_report_fails_and_releases_pool(self):
        self.team("a", {"id": "one", "role": "worker"}, {"id": "two", "role": "worker"})
        first = self.dispatch("a", "one")
        self.terminals[first["terminalName"]]["state"] = "finished"
        result = self.tick()
        self.assertEqual(result["recovered"][0]["status"], "failed")
        self.assertEqual(self.node("a", "one")["evidence"], ["Worker terminal ended without a report."])
        self.assertEqual(result["dispatched"][0]["nodeId"], "two")

    def test_cancellation_keeps_pool_reserved_until_terminal_stops(self):
        self.team("a", {"id": "one", "role": "worker"}, {"id": "two", "role": "worker"})
        run = self.dispatch("a", "one")
        self.workflow("node.cancel", "a", "one", attempt=1)

        def delayed_stop(*args):
            if args[0] == "kill":
                return {"state": "live"}
            return self.herdr(*args)

        self.hc.side_effect = delayed_stop
        result = self.tick()
        self.assertEqual(result["recovered"][0]["status"], "stopping")
        self.assertIn("concurrency full", result["errors"][0]["error"])
        self.terminals[run["terminalName"]]["state"] = "finished"
        result = self.tick()
        self.assertEqual(result["recovered"][0]["status"], "cancelled")
        self.assertEqual(result["dispatched"][0]["nodeId"], "two")

    def git_commit(self, message):
        subprocess.run(["git", "-C", self.cwd, "-c", "user.name=Dispatch Test",
                        "-c", "user.email=dispatch@example.invalid",
                        "commit", "--allow-empty", "-qm", message], check=True)

    def init_git(self):
        subprocess.run(["git", "init", "-q", self.cwd], check=True)
        (self.cwd / "tracked.txt").write_text("original", encoding="utf-8")
        subprocess.run(["git", "-C", self.cwd, "add", "tracked.txt"], check=True)
        self.git_commit("seed")

    def test_feature_workflows_reuse_worktrees_within_lane_and_isolate_between_lanes(self):
        self.init_git()
        self.config["pools"]["main"]["max_concurrency"] = 4
        self.team("feature-team", {"id": "design", "role": "architect", "lane": "A"},
                  {"id": "build", "role": "developer", "lane": "A", "dependsOn": ["design"]},
                  {"id": "variant", "role": "developer", "lane": "B"})
        first = self.dispatch("feature-team", "design")
        variant = self.dispatch("feature-team", "variant")
        self.assertNotEqual(first["cwd"], variant["cwd"])
        Path(first["cwd"], "handoff").write_text("design A")
        self.workflow("node.report", "feature-team", "design", attempt=1, status="done", evidence="design validated")
        self.tick()
        work = self.node("feature-team", "build")
        self.assertEqual(work["status"], "running")
        launch = self.launches[-1]
        self.assertEqual(launch[launch.index("--cwd") + 1], first["cwd"])
        self.assertFalse(Path(variant["cwd"], "handoff").exists())

    def test_worktrees_isolate_independent_and_race_nodes_with_policy_override(self):
        self.init_git()
        self.config["pools"]["main"]["max_concurrency"] = 5
        self.config["workspace"] = "worktree"
        self.team("a", {"id": "independent", "role": "independent", "workspace": "shared"},
                  {"id": "race1", "role": "worker", "workspace": "shared", "race": "trial"},
                  {"id": "race2", "role": "worker", "workspace": "shared", "race": "trial"},
                  {"id": "configured", "role": "worker"},
                  {"id": "shared", "role": "worker", "workspace": "shared"})
        runs = {run["nodeId"]: Path(run["cwd"]) for run in self.tick()["dispatched"]}
        self.assertEqual(len(set(runs.values())), 5)
        self.assertEqual(runs["shared"], self.cwd)
        (runs["race1"] / "tracked.txt").write_text("changed", encoding="utf-8")
        for node in ("independent", "configured", "race2"):
            self.assertEqual(runs[node].parent, self.root / "worktrees")
            self.assertEqual((runs[node] / "tracked.txt").read_text(encoding="utf-8"), "original")
        self.assertEqual((self.cwd / "tracked.txt").read_text(encoding="utf-8"), "original")

    def test_race_template_worktrees_pin_same_baseline_after_head_moves(self):
        self.init_git()
        self.config["pools"]["main"]["max_concurrency"] = 2
        self.team("a", {"id": "candidate-a", "role": "worker", "workspace": "worktree"},
                  {"id": "candidate-b", "role": "worker", "workspace": "worktree"})
        first = self.dispatch("a", "candidate-a")
        self.git_commit("advance shared HEAD")
        second = self.dispatch("a", "candidate-b")
        self.assertNotEqual(first["cwd"], second["cwd"])
        self.assertEqual(first["baseline"], second["baseline"])
        self.assertNotEqual(second["baseline"], dispatch._git(self.cwd, "rev-parse", "HEAD"))
        for run in (first, second):
            self.assertEqual(dispatch._git(run["cwd"], "rev-parse", "HEAD"), run["baseline"])
            self.assertEqual(dispatch._git(run["cwd"], "branch", "--show-current"), "")
        recovered, _ = self.tick()["recovered"]
        self.assertEqual((recovered["reason"], recovered["baseline"]), (first["reason"], first["baseline"]))

    def test_legacy_attempt_schema_migrates(self):
        self.team("a", {"id": "one", "role": "worker"})
        with dispatch._transaction(self.database) as db:
            db.execute("ALTER TABLE dispatch_attempts DROP COLUMN reason")
            db.execute("ALTER TABLE dispatch_attempts DROP COLUMN baseline")
        attempt = self.dispatch("a", "one")
        self.assertIn("selected standard", attempt["reason"])
        self.assertIsNone(attempt["baseline"])

    def test_scheduler_can_start_before_first_team(self):
        path = self.root / "another-home" / "teams.sqlite3"
        self.assertEqual(dispatch.scheduler(path, {"once": True}),
                         {"dispatched": [], "recovered": [], "errors": []})


if __name__ == "__main__":
    unittest.main()
