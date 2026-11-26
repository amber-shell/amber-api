"""SEC-12: the server, worker and watcher refuse to start with dangerous settings (manifest invariant 12:
ENV=dev, test_init_data and simulated money are never enabled on prod).

On prod dev mode is a hole: test_init_data lets anyone in, simulated money sets "Funded" without money, test addresses
instead of user wallets go into the escrow.

Rules:
  - ENV - only dev or prod (a typo = refusal: otherwise "prod" with a typo could silently become neither dev nor prod);
  - not dev (prod): REQUIRE_WALLETS=1, CHAIN_MODE not simulate, the database password not postgres and not empty (OPS-01);
  - dev on mainnet - not allowed: dev features (test_init_data, faucet, time machine) next to real money.
"""
import os
from urllib.parse import unquote, urlsplit

WEAK_DB_PASSWORDS = {"", "postgres", "password", "admin"}


def db_password(database_url: str) -> str:
    """Password from DATABASE_URL (postgresql+asyncpg://user:password@host/db); none - an empty string."""
    return unquote(urlsplit(database_url).password or "")


def startup_problems(*, env: str, require_wallets: bool, chain_mode: str, network: str,
                     database_password: str | None = None) -> list[str]:
    problems = []
    if env not in ("dev", "prod"):
        problems.append(f"ENV={env!r}: only dev or prod is allowed")
    if env != "dev":
        if not require_wallets:
            problems.append("REQUIRE_WALLETS=0 on prod: test addresses would go into the escrow instead of user wallets")
        if chain_mode == "simulate":
            problems.append("CHAIN_MODE=simulate on prod: money is simulated, \"Funded\" would be set without money")
        if database_password is not None and database_password in WEAK_DB_PASSWORDS:
            problems.append("weak database password on prod: set POSTGRES_PASSWORD in .env (OPS-01)")
    if env == "dev" and network == "mainnet":
        problems.append("ENV=dev on mainnet: dev features (test_init_data, faucet, time machine) next to real money")
    return problems


def check_startup(process: str) -> None:
    """Call at process start. If there are problems - stop the process with a clear message."""
    from app.chain.client import get_network
    from app.chain.config import CHAIN_MODE
    from app.database import DATABASE_URL
    from app.safety import config_problems
    problems = startup_problems(env=os.getenv("ENV", "prod"), require_wallets=os.getenv("REQUIRE_WALLETS", "1") == "1",
                                chain_mode=CHAIN_MODE, network=get_network(),
                                database_password=db_password(DATABASE_URL))
    problems += config_problems()   # SEC-02: circuit breaker limits not below one deal
    from app.aml import mode_problems
    problems += mode_problems()     # SEC-15: AML_MODE - only off / monitor / enforce
    if problems:
        raise SystemExit(f"[{process}] dangerous settings, startup stopped (SEC-12): " + "; ".join(problems))
