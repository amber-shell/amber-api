"""Rate limiting (SEC-12), "I am alive" marks and the emergency deadline (OPS-04) - pure functions."""
from datetime import datetime, timedelta

from app.heartbeat import STALE, is_stale
from app.ratelimit import RateLimiter, client_ip, is_heavy, is_public
from app.watcher import emergency_moved


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_bucket_burst_and_refill():
    clock = Clock()
    rl = RateLimiter(60, now=clock)          # 60 per minute = 1 per second, burst up to 60
    assert all(rl.allow("a")[0] for _ in range(60)), "a burst within the bucket passes"
    ok, retry = rl.allow("a")
    assert not ok and retry == 1, "the 61st right away - denied, retry in 1 sec"
    assert rl.allow("b")[0], "another key has its own bucket"
    clock.t += 1
    assert rl.allow("a")[0] and not rl.allow("a")[0], "exactly one token refilled per second"
    clock.t += 3600
    assert sum(rl.allow("a")[0] for _ in range(100)) == 60, "the bucket does not grow beyond its capacity"


def test_idle_keys_forgotten():
    clock = Clock()
    rl = RateLimiter(10, now=clock)
    rl.allow("x")
    clock.t += 700
    rl.allow("y")
    assert "x" not in rl.buckets, "a long-silent key is forgotten (memory is bounded)"


def test_client_ip():
    assert client_ip({"x-forwarded-for": "6.6.6.6, 1.2.3.4"}, "10.0.0.1") == "1.2.3.4", "take the address appended by the proxy"
    assert client_ip({}, "10.0.0.1") == "10.0.0.1"
    assert client_ip({}, None) == "unknown"


def test_heavy_and_public_paths():
    assert is_heavy("POST", "/api/deals")
    assert is_heavy("POST", "/api/deals/abc/deposit/signed")
    assert is_heavy("POST", "/api/files")
    assert not is_heavy("GET", "/api/deals/abc")
    assert not is_heavy("POST", "/api/deals/abc/approve"), "regular deal actions - the regular bucket"
    assert is_public("/api/public/deal-check") and not is_public("/api/deals/my")


def test_heartbeat_stale():
    now = datetime(2026, 11, 17, 12, 0)
    assert not is_stale(now - timedelta(minutes=1), now)
    assert is_stale(now - STALE - timedelta(seconds=1), now)
    assert not is_stale(None, now, started_at=now - timedelta(minutes=1)), "just started - no marks yet, not an alarm"
    assert is_stale(None, now, started_at=now - STALE - timedelta(minutes=1)), "running for a long time without a mark - alarm"


def test_emergency_moved():
    assert not emergency_moved(1000, 1000, 900), "escrow = target"
    assert not emergency_moved(1050, 1000, 900), "within the tolerance"
    assert emergency_moved(2000, 1000, 900), "escrow later than the target - moved by someone other than our worker"
    assert not emergency_moved(1500, None, 1500), "old deal without a target: compare with the known deadline"
    assert not emergency_moved(5000, None, None), "nothing known - no alarm"
