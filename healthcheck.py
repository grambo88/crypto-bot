"""Docker runs this every minute. It fails if the dashboard doesn't answer or
no scan has finished for 20 minutes. Docker only reports that as "unhealthy"
in `docker compose ps`; it doesn't restart the bot because of it."""
import json
import sys
import urllib.request
from datetime import datetime, timezone

with urllib.request.urlopen("http://127.0.0.1:8765/api/state", timeout=8) as r:
    last = json.load(r).get("last_scan_finished")

if last:  # empty until the first scan finishes
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds()
    if age > 20 * 60:
        sys.exit(f"last scan finished {age / 60:.0f} minutes ago")
