"""Connection to the TON blockchain via toncenter (HTTP API v2).

Reading does not need a wallet key, only a toncenter API key (free): bot "toncenter.com bot"
@tonapibot -> API keys -> Testnet/Mainnet tab -> Create API key. A toncenter key is 64 hex characters.
Do NOT confuse it with a TonAPI key from tonconsole.com (a different service; 71 characters, capital letters and
digits) - toncenter answers such a key with 401 "API key does not exist".
The key is bound to a network: a testnet key does not work on mainnet (error 403 "Network not allowed").

Environment variables (.env):
    TON_NETWORK        - testnet | mainnet (testnet by default)
    TONCENTER_API_KEY  - toncenter key for this network (works without a key too, but slower and with a stricter limit)
    TONCENTER_RPS      - requests per second allowed by the plan (Free with a key = 10 per the toncenter bot,
                         without a key = 1; default 1 - safe without a key)

tonutils 2.5.1 behaviour (from the library code):
    - if a key is passed, the library does NOT rate-limit by itself -> we pass rps_limit explicitly;
    - by default a 429 "too many requests" is not retried -> we pass DEFAULT_HTTP_RETRY_POLICY
      (retry on 429 and transient server errors, with increasing backoff, at most 30 sec in total).
"""
import os

from ton_core import NetworkGlobalID
from tonutils.clients import ToncenterClient
from tonutils.types import DEFAULT_HTTP_RETRY_POLICY

NETWORKS = {
    "testnet": NetworkGlobalID.TESTNET,
    "mainnet": NetworkGlobalID.MAINNET,
}


def get_network() -> str:
    """Network name from TON_NETWORK. An unknown value is an error (better to fail than to read the wrong network)."""
    name = os.getenv("TON_NETWORK", "testnet").strip().lower()
    if name not in NETWORKS:
        raise RuntimeError(f"TON_NETWORK must be testnet or mainnet, not {name!r}")
    return name


def make_toncenter_client() -> ToncenterClient:
    """toncenter client with a rate limiter and retry on 429.

    Use via `async with make_toncenter_client() as client: ...` - this guarantees the connection
    is closed.
    """
    api_key = os.getenv("TONCENTER_API_KEY", "").strip() or None
    rps = int(os.getenv("TONCENTER_RPS", "1"))
    # A window slightly longer than a second - margin so we never hit the limit exactly.
    # Without a key we use the library's own window (1.3 sec): the keyless limit is stricter.
    period = 1.1 if api_key else 1.3

    return ToncenterClient(
        NETWORKS[get_network()],
        api_key=api_key,
        rps_limit=rps,
        rps_period=period,
        retry_policy=DEFAULT_HTTP_RETRY_POLICY,
    )
