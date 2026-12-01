import datetime as dt
import unittest

import quotas
from official_quota import codex_windows, gemini_windows


class PreferenceTests(unittest.TestCase):
    def pick(self, remaining, *, stale=False, occupied=0):
        now = dt.datetime.now(dt.timezone.utc)
        pool = {"provider":"official_query","windows":["week"],"max_concurrency":1,
                "source":{"type":"file","path":"unused"}}
        cfg = {"pools":{"preferred":pool,"economy":pool}, "routes":[], "modelPreferences":{
            "pi":{"preferred":["glm"],"economy":["deepseek"]}}}
        snapshots = {}
        for name, model, amount in [("preferred","glm",remaining),("economy","deepseek",100)]:
            cfg["routes"].append({"name":name,"pool":name,"agent":"pi","model":model,"roles":["*"],
                                  "difficulties":["*"],"argv":["pi","--model","{model}"]})
            time = now - dt.timedelta(days=1) if stale and name == "preferred" else now
            snapshots[name] = {"data":{"captured_at":time.isoformat(),"windows":{
                "week":{"remaining":amount,"unit":"percent"}}}}
        return quotas.select_route(cfg,"worker","low",{"preferred":occupied},now=now,snapshots=snapshots)["model"]

    def test_threshold(self):
        self.assertEqual(self.pick(21),"glm")
        self.assertEqual(self.pick(20),"deepseek")
        self.assertEqual(self.pick(0),"deepseek")
        for value, stale, active in [(21,False,1),(10,True,0),(None,False,0)]:
            with self.assertRaises(ValueError):
                self.pick(value,stale=stale,occupied=active)

    def test_official_windows(self):
        self.assertEqual(codex_windows({"rateLimits":{"primary":{"usedPercent":30},"secondary":{"usedPercent":80}}})["eligible"]["remaining"],20)
        self.assertEqual(gemini_windows({"buckets":[{"modelId":"m","remainingFraction":0.2}]})["m/REQUESTS"]["remaining"],20)

