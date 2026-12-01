"""Local rolling request budget based on an authorized switch proxy log."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time


def snapshot(path, provider, limit, hours, now):
    if not provider or limit <= 0 or hours <= 0:
        raise ValueError("provider, positive request limit and window hours are required")
    start = now - hours * 3600
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        # Switch versions store Unix seconds or milliseconds. Only aggregate counts are read.
        when = "(CASE WHEN created_at > 100000000000 THEN created_at / 1000 ELSE created_at END)"
        used = db.execute(f"SELECT COUNT(*) FROM proxy_request_logs WHERE provider_id=? AND {when}>? AND {when}<=?",
                          (provider,start,now)).fetchone()[0]
        if not db.execute("SELECT 1 FROM proxy_request_logs WHERE provider_id=? LIMIT 1",(provider,)).fetchone():
            raise ValueError("provider has no observed usage")
    return {"captured_at":datetime.fromtimestamp(now,timezone.utc).isoformat(),
            "windows":{"local_requests":{"remaining":max(0,limit-used),"limit":limit,"unit":"requests"}}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("provider")
    parser.add_argument("request_limit", type=int)
    parser.add_argument("hours", type=float)
    args = parser.parse_args()
    try:
        print(json.dumps(snapshot(args.database,args.provider,args.request_limit,args.hours,time.time())))
    except (OSError,sqlite3.Error,ValueError) as exc:
        parser.exit(1,f"Switch usage source unavailable: {exc}\n")

