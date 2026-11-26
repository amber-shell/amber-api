// Shared helpers for escrow scripts on testnet.
//
// Roles in a test run:
//   deployer   - customer (holds 100 000 tUSDT) and at the same time the platform operator (pays gas, sends Release/Refund);
//   executor   - executor (receives the payout);
//   fee-wallet - platform fee wallet;
//   arbiter    - arbiter.
// In production the customer and the operator are different wallets; here they are combined to avoid moving tUSDT and
// GRAM between wallets.

import "@acton/env"
import "@acton/io"
import "@acton/emulation/network"
import "@acton/emulation/scripts"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"
import "@wrappers/JettonMinter.gen"
import "@wrappers/JettonWallet.gen"
import "@wrappers/jetton-helpers"

// tUSDT minter on testnet; can be overridden in .env
const TUSDT_MINTER_TESTNET = "kQDtiEmltj3K-4wetEB8kLLYLCTaPwlsIIEXg2-v93t346XY"

const DEPLOY_VALUE = 300000000      // 0.3 GRAM for the deploy: 0.05 minter request + 0.15 emergency reserve + margin
const OPERATOR_VALUE = 300000000    // 0.3 GRAM attached to operator commands; the unspent part returns
const DEPOSIT_VALUE = 300000000     // 0.3 GRAM attached to the deposit; the unspent part returns
const DEPOSIT_FORWARD_TON = 50000000 // 0.05 GRAM for the escrow notification (as our frontend does)

// Wallet address by name from wallets.toml.
// With --net: the real wallet (Acton signs with its key).
// Without --net (rehearsal): the address from .env, so the rehearsal runs from the same addresses as the real run.
fun walletAddress(name: string, envName: string): address {
    if (net.isBroadcasting()) {
        return scripts.wallet(name).address;
    }
    return env<address>(envName) ?? scripts.wallet(name).address;
}

fun deployerAddress(): address { return walletAddress("deployer", "DEPLOYER_ADDRESS"); }
fun executorAddress(): address { return walletAddress("executor", "EXECUTOR_ADDRESS"); }
fun feeWalletAddress(): address { return walletAddress("fee-wallet", "FEE_WALLET_ADDRESS"); }
fun arbiterAddress(): address { return walletAddress("arbiter", "ARBITER_ADDRESS"); }

fun minterAddress(): address {
    return env<address>("JETTON_MINTER_ADDRESS") ?? address(TUSDT_MINTER_TESTNET);
}

fun printMode() {
    if (net.isBroadcasting()) {
        println("MODE: real send to the network (--net)");
    } else {
        println("MODE: rehearsal in the emulator, nothing is sent to the network");
    }
}

fun stateName(state: int): string {
    if (state == STATE_INITIALIZING) { return "0 INITIALIZING (waiting for the minter)"; }
    if (state == STATE_AWAITING_DEPOSIT) { return "1 AWAITING_DEPOSIT (waiting for the deposit)"; }
    if (state == STATE_FUNDED) { return "2 FUNDED (money deposited)"; }
    if (state == STATE_RELEASED) { return "3 RELEASED (paid out to the executor)"; }
    if (state == STATE_REFUNDED) { return "4 REFUNDED (refunded to the customer)"; }
    if (state == STATE_CANCELLED) { return "5 CANCELLED (cancelled before the deposit)"; }
    return "unknown";
}

// tUSDT: 6 decimals, 1 tUSDT = 1 000 000 minimal units
fun printUsdt(label: string, amount: int) {
    println("  {}: {}.{:06} tUSDT", label, amount / 1000000, amount % 1000000);
}

fun usdtBalanceOf(minter: JettonMinter, owner: address): coins {
    return JettonWallet { address: minter.getWalletAddress(owner) }.getJettonBalance();
}

// Whether there is an escrow at the address; if not - a clear message instead of a get-method error
fun escrowExists(escrowAddress: address): bool {
    if (scripts.isContractDeployed(escrowAddress)) {
        return true;
    }
    println("Escrow {} is not deployed (a typo in the address, or the network has not processed the transaction yet)", escrowAddress);
    return false;
}

fun printEscrowInfo(escrowAddress: address) {
    if (!escrowExists(escrowAddress)) {
        return;
    }
    val escrow = Escrow.fromAddress(escrowAddress);
    val data = escrow.getEscrowData();
    val minter = JettonMinter.fromAddress(data.jettonMinter);

    println("ESCROW {}", escrowAddress);
    println("  state: {}", stateName(data.state));
    println("  failed transfer flags: {}", data.failedTransfers);
    println("  emergency deadline (unix): {}", data.emergencyAt);
    println("  emergency deadline cap (unix, v3): {}", data.emergencyCap);
    println("  dealId: 0x{:x}", data.dealId);
    println("  terms fingerprint: {:x}", data.termsHash);
    printUsdt("deal amount", data.amount);
    printUsdt("fee", data.feeAmount);
    printUsdt("payout to the executor", data.payoutAmount);
    println("  escrow jetton wallet: {}", data.jettonWallet);
    println("  GRAM on the contract (emergency reserve): {:gram}", scripts.fetchAccountBalance(escrowAddress));
    println("tUSDT BALANCES");
    printUsdt("escrow", usdtBalanceOf(minter, escrowAddress));
    printUsdt("customer", usdtBalanceOf(minter, data.customer));
    printUsdt("executor", usdtBalanceOf(minter, data.executor));
    printUsdt("fee wallet", usdtBalanceOf(minter, data.feeWallet));
}
