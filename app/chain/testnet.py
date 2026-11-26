"""Test testnet addresses - only for dev commands, never used in production.

Roles in test deals: deployer - customer (holds tUSDT); executor - executor; fee-wallet - fee;
arbiter - arbiter; operator - wallet from .env.operator (deals 5+) or deployer (deals 1-4, Acton).
"""
from ton_core import Address

DEPLOYER = Address("kQD4vuNPHDN_vuU4haB0rHzKL8YmAykIQgmTZcPjJXbSNOm_")
EXECUTOR = Address("kQAZrIonpqUuEltpD2b0trq6ggYayAFQLr19KnaCbtW_KAnr")
FEE_WALLET = Address("kQAqjJHDKsY1rXSQC-pu6nBTWtqlZGeUkoIlmzXuS0yUJg4J")
ARBITER = Address("kQDOmgP5nLeWnCIGF7m_zxsDxxSWnQh5YjNjoRqjJV3N5iIl")
TUSDT_MINTER = Address("kQDtiEmltj3K-4wetEB8kLLYLCTaPwlsIIEXg2-v93t346XY")
OPERATOR = Address("0QAISrPVe-QaoHjyrHSOi2Yag6kJR3g0uJU3Haq_VXTYIi4E")  # operator wallet

KNOWN = {
    DEPLOYER: "deployer",
    EXECUTOR: "executor",
    FEE_WALLET: "fee-wallet",
    ARBITER: "arbiter",
    TUSDT_MINTER: "tUSDT minter",
    OPERATOR: "operator",
}

# Test deal terms (as in the Acton deploy.tolk scripts): 900 tUSDT, 1 %, test terms fingerprint
TEST_AMOUNT = 900_000_000
TEST_FEE_BPS = 100
TEST_TERMS_HASH = 0x9A8862D2EDB671C3B753AF7186AFD09A973AD88A7089AE223811D56E9CF048C4
