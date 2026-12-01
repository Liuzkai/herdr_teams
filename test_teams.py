import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import teams


class ProjectsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.enterContext(patch.multiple(teams, HOME=self.home, DB=self.home / "test.sqlite"))
        self.payload = {"cwd":str(self.home),"title":"Build","project":"space-a"}

    def test_scope_and_reopen(self):
        first = teams.run("team.create", self.payload)["id"]
        second = teams.run("team.create", self.payload)["id"]
        self.assertNotEqual(first, second)
        teams.run("memory.add", {"scope":first,"body":"Chosen design A","source":"review"})
        self.assertEqual([], teams.run("memory.list",{"scope":second}))
        self.assertEqual("Chosen design A",teams.run("memory.list",{"scope":first})[0]["body"])
        teams.run("team.link",{"teamId":second,"upstream":first})
        with self.assertRaises(ValueError):
            teams.run("team.link",{"teamId":first,"upstream":second})
        snapshot = teams.run("snapshot",{})
        self.assertEqual([first],snapshot["teams"][0]["upstream"])

    def test_invalid_template_rolls_back(self):
        with self.assertRaises(ValueError):
            teams.run("team.create",dict(self.payload,template="../outside.json"))
        self.assertEqual([], teams.run("snapshot",{})["teams"])

    def test_pause_and_resume(self):
        team = teams.run("team.create", self.payload)["id"]
        for op, expected in [("team.pause",True),("team.resume",False)]:
            teams.run(op,{"teamId":team})
            self.assertEqual(teams.run("snapshot",{})["teams"][0]["paused"],expected)

    def test_projects_persist_without_teams_and_define_new_team_cwd(self):
        first_dir = self.home / "Project One"
        second_dir = self.home / "Project Two"
        first_dir.mkdir()
        second_dir.mkdir()
        first = teams.run("project.create", {"cwd": str(first_dir)})
        second = teams.run("project.create", {"name": "Second", "cwd": str(second_dir)})
        self.assertEqual("Project One", first["name"])
        self.assertEqual([first, second], teams.run("snapshot", {})["projects"])
        with self.assertRaisesRegex(ValueError, "already registered"):
            teams.run("project.create", {"cwd": str(first_dir / ".")})
        with self.assertRaisesRegex(ValueError, "Unknown project"):
            teams.run("team.create", {"project": "missing", "title": "Build"})

        team_id = teams.run("team.create", {"project": first["id"], "title": "Build"})["id"]
        teams.run("project.update", {"projectId": first["id"], "name": "Renamed", "cwd": str(self.home)})
        next_id = teams.run("team.create", {"project": first["id"], "title": "Verify"})["id"]
        snapshot = teams.run("snapshot", {})
        found = {team["id"]: team for team in snapshot["teams"]}
        self.assertEqual((first["id"], str(first_dir.resolve())), (found[team_id]["project"], found[team_id]["cwd"]))
        self.assertEqual((first["id"], str(self.home.resolve())), (found[next_id]["project"], found[next_id]["cwd"]))
        self.assertEqual({"Renamed", "Second"}, {project["name"] for project in snapshot["projects"]})

    def test_migrates_legacy_space_projects_without_moving_existing_teams(self):
        legacy_dir = str(self.home / "old project folder")
        other_cwd = str(self.home / "subdirectory")
        with sqlite3.connect(teams.DB) as db:
            db.execute("CREATE TABLE teams (id TEXT PRIMARY KEY, project TEXT NOT NULL, "
                       "cwd TEXT NOT NULL, title TEXT NOT NULL, revision INTEGER, config TEXT)")
            for team_id, cwd in (("first", legacy_dir), ("second", other_cwd)):
                db.execute("INSERT INTO teams VALUES (?, 'space-a', ?, 'Build', 0, '{}')", (team_id, cwd))
        db.close()
        snapshot = teams.run("snapshot", {})
        self.assertEqual([{"id": "space-a", "name": "old project folder", "cwd": legacy_dir}], snapshot["projects"])
        self.assertEqual([("second", other_cwd), ("first", legacy_dir)],
                         [(team["id"], team["cwd"]) for team in snapshot["teams"]])
        self.assertEqual(snapshot["projects"], teams.run("snapshot", {})["projects"])

    def test_workflow_stages_follow_dependencies_and_progress_counts_done_nodes(self):
        team = teams.run("team.create", self.payload)["id"]
        nodes = [
            {"id": "review", "role": "reviewer", "dependsOn": ["dev-b", "dev-a"]},
            {"id": "dev-b", "role": "worker", "dependsOn": ["plan"]},
            {"id": "plan", "role": "planner"},
            {"id": "dev-a", "role": "worker", "dependsOn": ["plan"]},
        ]
        teams.run("workflow.apply", {"teamId": team, "requestId": "plan-test", "baseRevision": 0, "nodes": nodes})
        teams.run("node.claim", {"teamId": team, "nodeId": "plan"})
        teams.run("node.report", {"teamId": team, "nodeId": "plan", "attempt": 1,
                                 "status": "done", "evidence": "Plan reviewed"})
        summary = teams.run("snapshot", {})["teams"][0]
        self.assertEqual([["plan"], ["dev-a", "dev-b"], ["review"]], summary["workflowStages"])
        self.assertEqual(25, summary["progressPercent"])

    def test_shared_intake_uses_settings_and_reopens_live_terminal(self):
        intake_dir = self.home / "Shared Intake"
        intake_dir.mkdir()
        with patch.object(teams, "hc", return_value={}):
            with self.assertRaisesRegex(ValueError, "Teams Settings"):
                teams.run("intake.start", {})
        with self.assertRaises(OSError):
            teams.run("settings.update", {"intakeCwd": str(self.home / "missing")})
        settings = teams.run("settings.update", {"intakeCwd": str(intake_dir)})
        self.assertEqual(settings, teams.run("settings.get", {}))
        self.assertEqual(settings, teams.run("snapshot", {})["settings"])
        with patch.object(teams, "hc", side_effect=[{}, {"address": "t1"}]) as core:
            self.assertEqual({"terminal": "t1"}, teams.run("intake.start", {"cwd": str(self.home)}))
            launch = core.call_args.args
            self.assertEqual(str(intake_dir.resolve()), launch[launch.index("--cwd") + 1])
        with patch.object(teams, "hc", return_value={"address": "t1", "state": "live"}) as core:
            self.assertEqual({"terminal": "t1"}, teams.run("intake.start", {}))
            core.assert_called_once_with("get", "teams-intake")

    def test_leader_reopens_and_offline_assistant_receives_durable_report(self):
        team = teams.run("team.create", self.payload)["id"]
        with patch.object(teams, "hc", side_effect=[{}, {"address":"t1"}]) as core:
            self.assertEqual({"terminal":"t1"}, teams.run("orchestrator.start", {"teamId":team}))
            self.assertIn(self.payload["title"], core.call_args.args[-1])
        with patch.object(teams, "hc", return_value={"state":"live","address":"t1"}) as core:
            teams.run("orchestrator.start", {"teamId":team})
            self.assertEqual(core.call_count, 1)
        with patch.object(teams, "hc", return_value={}):
            result = teams.run("orchestrator.report", {"teamId":team, "body":"Accepted revision"})
        self.assertFalse(result["notified"])
        self.assertEqual("Accepted revision", teams.run("memory.list", {"scope":"intake"})[0]["body"])
        with teams.transaction() as db:
            db.execute("UPDATE team_notices SET retry_after=0")
        with patch.object(teams, "hc", side_effect=[{"state":"live","address":"t2"}, {}]) as core:
            self.assertTrue(teams.run("notices.tick", {})["notified"])
            self.assertFalse(teams.run("notices.tick", {})["notified"])
            self.assertEqual(core.call_args.args[0], "send")

    def test_append_two_workflows_and_replay_after_another_edit(self):
        team = teams.run("team.create", self.payload)["id"]
        base = {"teamId":team, "requestId":"first", "baseRevision":0, "lane":"A",
                "nodes":[{"id":"plan","role":"researcher"},{"id":"build","role":"developer","dependsOn":["plan"]}]}
        teams.run("workflow.add", base)
        teams.run("node.claim", {"teamId":team, "nodeId":"A/plan"})
        teams.run("workflow.add", dict(base, requestId="second", baseRevision=1, lane="B"))
        self.assertEqual({"revision":1}, teams.run("workflow.add", base))
        nodes = {n["id"]: n for n in teams.run("workflow.get", {"teamId":team})["nodes"]}
        self.assertEqual("running", nodes["A/plan"]["status"])
        self.assertEqual(["B/plan"], nodes["B/build"]["dependsOn"])
