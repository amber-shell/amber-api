"""SEC-12: request rate limiting - per IP and per user.

Without a limit anyone could flood the server with requests: slow the app down for others, burn our toncenter
request quota (every deposit check reads the blockchain) and clog the database.

Algorithm - token bucket: each key has a bucket of N tokens, each request takes one,
the bucket refills evenly (N per minute). A short burst (opening a page - 5-10 requests at once) passes,
a long stream above the norm gets 429 and a Retry-After header.

  - IP - in middleware (before auth; also protects against requests without login). Behind a proxy (ngrok, Caddy,
    nginx) the real address is the last one in X-Forwarded-For (appended by our proxy; anything to the left could be
    set by the client).
  - User - in the initData check (after the signature check: a key by Telegram ID cannot be forged, otherwise
    an attacker could "eat" someone else's bucket).
  - "Heavy" actions (create deal, deposit, files, wallet, faucet, public deal check) - a separate, smaller
    bucket: they read the blockchain, send bot messages or write files.

Counters live in the web API process memory (one process, uvicorn without multiple workers). A restart resets them -
that is fine. If the web API becomes several processes - move to a shared Redis.

Environment variables (requests per minute): RATE_IP_PER_MIN (300), RATE_USER_PER_MIN (120), RATE_HEAVY_PER_MIN (20),
RATE_PUBLIC_PER_MIN (10 - public deal check, per IP); TRUST_PROXY (1 - take the address from X-Forwarded-For).
"""
import math
import os
import time

RATE_IP_PER_MIN = int(os.getenv("RATE_IP_PER_MIN", "300"))
RATE_USER_PER_MIN = int(os.getenv("RATE_USER_PER_MIN", "120"))
RATE_HEAVY_PER_MIN = int(os.getenv("RATE_HEAVY_PER_MIN", "20"))
RATE_PUBLIC_PER_MIN = int(os.getenv("RATE_PUBLIC_PER_MIN", "10"))
TRUST_PROXY = os.getenv("TRUST_PROXY", "1") == "1"

MAX_KEYS = 100_000      # no more keys are kept in memory (protects the limiter itself from overflow)
IDLE_DROP = 600         # sec: a key without requests for this long is forgotten (its bucket is full anyway)

# Heavy actions: (method, path prefix, path suffix)
HEAVY = (
    ("POST", "/api/deals", None),                 # create deal (exact path)
    ("POST", "/api/deals/", "/deposit/request"),
    ("POST", "/api/deals/", "/deposit/signed"),
    ("POST", "/api/deals/", "/deposit/topup"),
    ("POST", "/api/deals/", "/attachment/send"),
    ("POST", "/api/files", None),
    ("POST", "/api/wallet/challenge", None),
    ("POST", "/api/wallet/proof", None),
    ("POST", "/api/dev/faucet", None),
    ("POST", "/api/me/invite/reset", None),
    ("POST", "/api/control/aml/check", None),     # SEC-15: manual address check (TonAPI requests)
    ("POST", "/api/analytics/export", None),      # business analytics: report + Excel + sending via the bot
)
PUBLIC_PATHS = ("/api/public/",)


class RateLimiter:
    """Token buckets per key. allow() -> (allowed, retry after how many seconds)."""

    def __init__(self, per_min: int, now=time.monotonic):
        self.capacity = float(per_min)
        self.rate = per_min / 60.0          # tokens per second
        self.now = now
        self.buckets: dict[str, tuple[float, float]] = {}   # key -> (tokens, when computed)
        self._last_sweep = now()

    def allow(self, key: str) -> tuple[bool, int]:
        t = self.now()
        self._sweep(t)
        tokens, last = self.buckets.get(key, (self.capacity, t))
        tokens = min(self.capacity, tokens + (t - last) * self.rate)
        if tokens >= 1:
            self.buckets[key] = (tokens - 1, t)
            return True, 0
        self.buckets[key] = (tokens, t)
        return False, max(1, math.ceil((1 - tokens) / self.rate))

    def _sweep(self, t: float) -> None:
        if t - self._last_sweep < 60 and len(self.buckets) < MAX_KEYS:
            return
        self._last_sweep = t
        self.buckets = {k: v for k, v in self.buckets.items() if t - v[1] < IDLE_DROP}
        if len(self.buckets) >= MAX_KEYS:   # attack from many addresses: forget the oldest ones
            keep = sorted(self.buckets.items(), key=lambda kv: kv[1][1])[-MAX_KEYS // 2:]
            self.buckets = dict(keep)


ip_limiter = RateLimiter(RATE_IP_PER_MIN)
user_limiter = RateLimiter(RATE_USER_PER_MIN)
heavy_limiter = RateLimiter(RATE_HEAVY_PER_MIN)
public_limiter = RateLimiter(RATE_PUBLIC_PER_MIN)


def client_ip(headers, peer: str | None) -> str:
    """Client address. Behind our proxy - the last address in X-Forwarded-For (appended by the proxy)."""
    if TRUST_PROXY:
        xff = headers.get("x-forwarded-for")
        if xff:
            last = xff.split(",")[-1].strip()
            if last:
                return last
    return peer or "unknown"


def is_heavy(method: str, path: str) -> bool:
    for m, start, end in HEAVY:
        if method != m:
            continue
        if end is None and path.rstrip("/") == start.rstrip("/"):
            return True
        if end is not None and path.startswith(start) and path.endswith(end):
            return True
    return False


def is_public(path: str) -> bool:
    return path.startswith(PUBLIC_PATHS)
