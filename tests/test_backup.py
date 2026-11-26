"""OPS-02: when to raise a backup alarm (app/heartbeat.backup_problem)."""
from datetime import datetime, timedelta

from app.heartbeat import backup_problem

NOW = datetime(2026, 11, 22, 12, 0)
LONG_AGO = NOW - timedelta(days=1)       # the web API has been running for a long time
JUST_NOW = NOW - timedelta(minutes=10)   # the web API has just started


def at(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat()


def test_fresh_copy_is_fine():
    ok = {"at": at(3), "every_hours": 6}
    assert backup_problem(ok, {"at": at(3), "ok": True, "every_hours": 6}, NOW, True, LONG_AGO) is None


def test_stale_after_two_missed_copies():
    # every 6 h: allow one miss + an hour of margin -> alarm after 13 h
    assert backup_problem({"at": at(12.9), "every_hours": 6}, None, NOW, True, LONG_AGO) is None
    assert backup_problem({"at": at(13.1), "every_hours": 6}, None, NOW, True, LONG_AGO) == "stale"
    # on dev too: the service was running and stopped
    assert backup_problem({"at": at(30), "every_hours": 6}, None, NOW, False, LONG_AGO) == "stale"


def test_never_configured():
    # prod: not a single report within an hour of running - "not set up"
    assert backup_problem(None, None, NOW, True, LONG_AGO) == "never"
    assert backup_problem(None, None, NOW, True, JUST_NOW) is None      # just started - wait
    # dev: backups are optional
    assert backup_problem(None, None, NOW, False, LONG_AGO) is None


def test_trying_but_failing():
    failing = {"at": at(0.2), "ok": False, "error": "BACKUP_AGE_RECIPIENT is not set", "every_hours": 6}
    assert backup_problem(None, failing, NOW, False, JUST_NOW) is None   # the first copy is not overdue yet
    assert backup_problem(None, failing, NOW, False, LONG_AGO) == "stale"
    # there was a successful copy, then attempts fail - look at the age of the successful one
    assert backup_problem({"at": at(20), "every_hours": 6}, failing, NOW, True, LONG_AGO) == "stale"
