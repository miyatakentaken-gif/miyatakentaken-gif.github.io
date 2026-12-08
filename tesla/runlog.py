"""Once-a-day guard for scheduled runs.

GitHub's cron can start minutes (sometimes close to an hour) late or a little
early, so the scripts accept a time window instead of an exact hour, and this
guard makes sure each job still runs at most once per day.
"""
import json
import os
import subprocess
from datetime import date
from pathlib import Path

RUNS_FILE = Path(__file__).with_name("runs.json")


def _load() -> dict:
    try:
        return json.loads(RUNS_FILE.read_text())
    except Exception:
        return {}


def already_ran(job: str, day: date) -> bool:
    if os.environ.get("GITHUB_ACTIONS"):
        subprocess.run(["git", "pull", "-q", "--rebase"], check=False)
    return _load().get(job) == day.isoformat()


def mark_ran(job: str, day: date) -> None:
    runs = _load()
    runs[job] = day.isoformat()
    RUNS_FILE.write_text(json.dumps(runs, indent=2, sort_keys=True) + "\n")
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    git = ["git", "-c", "user.name=github-actions", "-c", "user.email=github-actions@users.noreply.github.com"]
    subprocess.run(git + ["add", str(RUNS_FILE)], check=True)
    subprocess.run(git + ["commit", "-q", "-m", f"{job} ran {day.isoformat()}"], check=True)
    subprocess.run(["git", "pull", "-q", "--rebase"], check=True)
    subprocess.run(["git", "push", "-q"], check=True)
