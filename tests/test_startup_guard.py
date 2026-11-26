"""SEC-12: refusing to start with dangerous settings (app/startup_guard.py)."""
from app.startup_guard import db_password, startup_problems


def p(**kw):
    base = dict(env="prod", require_wallets=True, chain_mode="chain", network="mainnet", database_password="s3cretHex")
    return startup_problems(**{**base, **kw})


def test_prod_ok():
    assert p() == []
    assert p(network="testnet") == []


def test_prod_dangerous():
    assert any("REQUIRE_WALLETS" in x for x in p(require_wallets=False))
    assert any("simulate" in x for x in p(chain_mode="simulate"))
    assert len(p(require_wallets=False, chain_mode="simulate")) == 2


def test_env_typo():
    assert any("ENV" in x for x in p(env="prdo"))
    assert any("ENV" in x for x in p(env=""))


def test_dev():
    assert p(env="dev", network="testnet", require_wallets=False, chain_mode="simulate") == []   # the dev environment as is
    assert any("mainnet" in x for x in p(env="dev", network="mainnet"))


def test_db_password():
    assert any("database password" in x for x in p(database_password="postgres"))
    assert any("database password" in x for x in p(database_password=""))
    assert p(env="dev", network="testnet", database_password="postgres") == []      # allowed on dev
    assert p(chain_mode="testnet") == []                                            # old mode name
    assert db_password("postgresql+asyncpg://postgres:abc123@db:5432/ambershell") == "abc123"
    assert db_password("postgresql+asyncpg://postgres@db:5432/ambershell") == ""
