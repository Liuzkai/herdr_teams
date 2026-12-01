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
