"""Produce a normalized quota snapshot from the active official account."""
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Timer
import urllib.request


def codex_windows(result):
    limits = result.get("rateLimits") or {}
    windows = {}
    for name in ("primary","secondary"):
        raw = limits.get(name)
        if raw and isinstance(raw.get("usedPercent"), (int,float)):
            windows[name] = {"remaining":100 - raw["usedPercent"], "unit":"percent"}
            if raw.get("resetsAt"):
                windows[name]["resets_at"] = dt.datetime.fromtimestamp(raw["resetsAt"],dt.timezone.utc).isoformat()
    if windows:
        windows["eligible"] = min(windows.values(), key=lambda w: w["remaining"]).copy()
    return windows


def codex_query():
    executable = shutil.which("codex.exe") or shutil.which("codex")
    if os.name == "nt" and executable and Path(executable).suffix.lower() != ".exe":
        folder = Path(executable).parent / "node_modules/@openai/codex/node_modules/@openai"
        executable = next(folder.glob("codex-win32-*/vendor/*/bin/codex.exe"),executable)
    with subprocess.Popen([executable or "codex","app-server"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,text=True,encoding="utf-8") as server:
        timeout = Timer(8,server.kill)
        timeout.start()
        try:
            def send(message):
                server.stdin.write(json.dumps(message) + "\n")
                server.stdin.flush()

            def response(number):
                for line in server.stdout:
                    msg = json.loads(line)
                    if msg.get("id") == number:
                        if "error" in msg:
                            raise ValueError("Codex account quota unavailable")
                        return msg["result"]
                raise ValueError("Codex server closed before returning quota")

            send({"id":1,"method":"initialize","params":{"clientInfo":{"name":"herdr_teams","version":"1.0"}}})
            response(1)
            send({"method":"initialized"})
            send({"id":2,"method":"account/rateLimits/read","params":{}})
            return codex_windows(response(2))
        finally:
            timeout.cancel()
            server.kill()


def gemini_windows(result):
    windows = {}
    for bucket in result.get("buckets",[]):
        model = bucket.get("modelId")
        fraction = bucket.get("remainingFraction")
        if model and isinstance(fraction,(float,int)):
            key = model + "/" + bucket.get("tokenType","REQUESTS")
            remaining = fraction * 100
            if key not in windows or remaining < windows[key]["remaining"]:
                windows[key] = {"remaining":remaining,"unit":"percent","resets_at":bucket.get("resetTime")}
    return windows


def gemini_query():
    token = os.environ["GEMINI_QUOTA_ACCESS_TOKEN"]
    project = os.environ["GOOGLE_CLOUD_PROJECT"]
    req = urllib.request.Request("https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota",
          data=json.dumps({"project":project}).encode(), headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=7) as res:
        return gemini_windows(json.load(res))


if __name__ == "__main__":
    try:
        windows = {"codex":codex_query,"gemini":gemini_query}[sys.argv[1]]()
        if not windows:
            raise ValueError("no observable windows")
        print(json.dumps({"captured_at":dt.datetime.now(dt.timezone.utc).isoformat(),"windows":windows}))
    except (KeyError,IndexError,ValueError,OSError,subprocess.SubprocessError):
        sys.exit("Official quota source unavailable for the current account")

