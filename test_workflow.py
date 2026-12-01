import json
from pathlib import Path
import sqlite3
import unittest

import workflow


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("CREATE TABLE teams (id TEXT PRIMARY KEY, project TEXT, title TEXT, revision INTEGER)")
        self.db.executemany("INSERT INTO teams VALUES (?, 'p', 'Title', 0)", [("t",), ("other",)])
        workflow.init(self.db)

    def call(self, op, **payload):
        return workflow.handle(self.db, op, {"teamId": "t", **payload})

    def apply(self, nodes, revision=0, request="edit-1", **payload):
        return self.call("workflow.apply", nodes=nodes, baseRevision=revision, requestId=request, **payload)

    def statuses(self):
        return {node["id"]: node["status"] for node in self.call("workflow.get")["nodes"]}

    def test_init_and_operations_leave_the_transaction_to_the_caller(self):
        workflow.init(self.db)
        self.assertEqual(self.call("workflow.get"), {"revision": 0, "nodes": []})
        self.apply([{"id": "build", "role": "worker"}])
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])

    def test_claim_report_dependencies_and_report_replay(self):
        self.apply([
            {"id": "b", "role": "worker"},
            {"id": "join", "role": "reviewer", "dependsOn": ["b", "a"]},
            {"id": "a", "role": "worker", "prompt": "Build the first part"},
        ])
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.call("node.claim", nodeId="join")
        claim = self.call("node.claim", nodeId="a")
        self.assertEqual((claim["status"], claim["attempt"], claim["terminal"]), ("running", 1, None))
        self.assertEqual(claim["prompt"], "Build the first part")
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.call("node.claim", nodeId="a")
        self.db.execute("UPDATE nodes SET terminal='herdr:a' WHERE team='t' AND id='a'")
        report = dict(nodeId="a", attempt=1, status="done", outputs={"artifact": "a.txt"}, evidence=["checked"])
        result = self.call("node.report", **report)
        self.assertEqual(result, self.call("node.report", **report))
        self.assertEqual((result["outputs"], result["evidence"], result["terminal"]),
                         ({"artifact": "a.txt"}, ["checked"], "herdr:a"))
        with self.assertRaisesRegex(ValueError, "not running"):
            self.call("node.report", **{**report, "evidence": ["different"]})
        self.assertEqual(self.statuses(), {"a": "done", "b": "ready", "join": "blocked"})
        self.call("node.claim", nodeId="b")
        self.call("node.report", nodeId="b", attempt=1, status="done")
        self.assertEqual(self.statuses(), {"a": "done", "b": "done", "join": "ready"})
        self.assertEqual(self.call("workflow.get")["revision"], 1)

    def test_retry_cancel_and_stale_attempts(self):
        self.apply([
            {"id": "a", "role": "worker"},
            {"id": "b", "role": "reviewer", "dependsOn": ["a"]},
        ])
        self.assertEqual(self.call("node.cancel", nodeId="b", attempt=0)["status"], "cancelled")
        self.assertEqual(self.call("node.retry", nodeId="b")["status"], "blocked")
        self.call("node.claim", nodeId="a")
        self.db.execute("UPDATE nodes SET terminal='herdr:a' WHERE team='t' AND id='a'")
        self.call("node.report", nodeId="a", attempt=1, status="failed", evidence="failure")
        self.assertEqual(self.statuses()["b"], "blocked")
        node = self.call("node.retry", nodeId="a", attempt=1)
        self.assertEqual((node["status"], node["attempt"], node["terminal"], node["evidence"]),
                         ("ready", 1, None, None))
        self.assertEqual(self.call("node.claim", nodeId="a")["attempt"], 2)
        for op, fields in [("node.report", {"status": "done"}), ("node.cancel", {}), ("node.retry", {})]:
            with self.subTest(op=op), self.assertRaisesRegex(ValueError, "stale"):
                self.call(op, nodeId="a", attempt=1, **fields)
        result = self.call("node.cancel", nodeId="a", attempt=2)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.call("node.cancel", nodeId="a"), result)
        with self.assertRaisesRegex(ValueError, "not running"):
            self.call("node.report", nodeId="a", attempt=2, status="done")
        self.assertEqual(self.statuses()["b"], "blocked")

    def test_replacement_replay_conflicts_and_frozen_nodes(self):
        a = {"id": "a", "role": "worker"}
        b = {"id": "b", "role": "worker"}
        c = {"id": "c", "role": "reviewer", "dependsOn": ["b", "a"]}
        self.assertEqual(self.apply([a, b, c]), {"revision": 1})
        self.call("node.claim", nodeId="a")
        self.call("node.report", nodeId="a", attempt=1, status="failed")
        self.call("node.retry", nodeId="a")
        snapshot = self.call("workflow.get")
        with self.assertRaisesRegex(ValueError, "revision conflict"):
            self.apply([a], request="stale")
        for replacement in ([b], [{**a, "role": "reviewer"}], [{**a, "dependsOn": ["b"]}, b]):
            with self.subTest(replacement=replacement), self.assertRaisesRegex(ValueError, "frozen"):
                self.apply(replacement, revision=1, request="edit-2")
            self.assertEqual(self.call("workflow.get"), snapshot)
        self.assertEqual(self.apply([a, {**c, "dependsOn": ["a"]}], revision=1, request="edit-2"),
                         {"revision": 2})
        replay = [{**c, "dependsOn": ["a", "b"]}, b, {**a, "dependsOn": []}]
        self.assertEqual(self.apply(replay), {"revision": 1})
        with self.assertRaisesRegex(ValueError, "already used"):
            self.apply([a])
        self.assertEqual(self.statuses(), {"a": "ready", "c": "blocked"})
        self.assertEqual(self.call("workflow.get")["nodes"][0]["attempt"], 1)

    def test_invalid_graph_and_sql_failure_are_atomic(self):
        a = {"id": "a", "role": "worker"}
        b = {"id": "b", "role": "worker", "dependsOn": ["a"]}
        self.apply([a])
        snapshot = self.call("workflow.get")
        for nodes in ([a, a], [b], [{**a, "dependsOn": ["a"]}],
                      [{**a, "dependsOn": ["b"]}, b], [a, {**b, "dependsOn": ["a", "a"]}],
                      [{**a, "status": "done"}], [{**a, "role": " "}], {"nodes": []}):
            with self.subTest(nodes=nodes), self.assertRaises(ValueError):
                self.apply(nodes, revision=1, request="edit-2")
            self.assertEqual(self.call("workflow.get"), snapshot)
        self.db.execute("""CREATE TRIGGER reject_request BEFORE INSERT ON workflow_requests
                        BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test failure"):
            self.apply([], revision=1, request="edit-2")
        self.assertEqual(self.call("workflow.get"), snapshot)
        self.assertTrue(self.db.in_transaction)

    def test_teams_are_checked_and_isolated(self):
        a = {"id": "a", "role": "worker"}
        self.apply([a])
        self.apply([a], teamId="other")
        self.call("node.claim", nodeId="a")
        self.assertEqual(self.call("workflow.get", teamId="other")["nodes"][0]["status"], "ready")
        with self.assertRaisesRegex(ValueError, "unknown team"):
            self.call("workflow.get", teamId="missing")
        with self.assertRaisesRegex(ValueError, "unknown node"):
            self.call("node.claim", nodeId="missing")

    def test_bundled_templates(self):
        directory = Path(__file__).with_name("templates")
        for revision, (name, ready, count) in enumerate([
            ("default", {"planner"}, 3), ("parallel", {"planner"}, 4), ("solo", {"worker-1"}, 1),
        ]):
            with self.subTest(template=name):
                nodes = json.loads((directory / f"{name}.json").read_text(encoding="utf-8"))["nodes"]
                self.apply(nodes, revision=revision, request=name)
                statuses = self.statuses()
                self.assertEqual(len(statuses), count)
                self.assertEqual({node_id for node_id, status in statuses.items() if status == "ready"}, ready)


if __name__ == "__main__":
    unittest.main()
