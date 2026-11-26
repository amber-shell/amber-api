// Setting up a "deal" in the emulator: test USDT, participants, a deployed escrow.

import "@stdlib/strings"
import "@acton/emulation/network"
import "@acton/emulation/testing"
import "@acton/testing/expect"
import "@contracts/escrow-types"
import "@contracts/messages"
import "@contracts/storage"
import "@wrappers/Escrow.gen"
import "@wrappers/escrow-helpers"
import "@wrappers/JettonMinter.gen"
import "@wrappers/JettonWallet.gen"
import "@wrappers/jetton-helpers"

// v3: the executor receives exactly 900 USDT, the 1 % fee on top (9 USDT), the customer deposits 909. Minimal units (6 decimals).
const DEAL_AMOUNT = 909000000  // deposit
const DEAL_FEE = 9000000       // 9 USDT
const DEAL_PAYOUT = 900000000  // 900 USDT - exactly
const FEE = DEAL_FEE

const CUSTOMER_MINTED = 2000000000   // the customer has 2000 tUSDT
const TEST_DEAL_ID = 0x0123456789abcdef0123456789abcdef
const TEST_TERMS_HASH = 0x9a8862d2edb671c3b753af7186afd09a973ad88a7089ae223811d56e9cf048c4

const DEPLOY_VALUE = 300000000          // 0.3 GRAM for the escrow deploy
const OPERATOR_VALUE = 300000000        // 0.3 GRAM attached to operator commands (enough for 2 transfers)
const DEPOSIT_FORWARD_TON = 50000000    // 0.05 GRAM: the "notification gas" our frontend sets

// Emergency deadline in tests: a 20-day deal + 30 days of margin = 50 days from the deploy
const DAY = 86400
const EMERGENCY_DELAY = 50 * 86400

struct DealSetup {
    escrow: Escrow
    minter: JettonMinter
    admin: Treasury
    customer: Treasury
    executor: Treasury
    feeWallet: Treasury
    operatorWallet: Treasury
    arbiter: Treasury
    outsider: Treasury
    customerWallet: JettonWallet
}

fun buildTestMetadata(uri: string): cell {
    var metadata: OnchainMetadataReply = { contentDict: [] };
    metadata.contentDict.set("uri".sha256(), uri.prefixWith00());
    return metadata.toCell();
}

fun walletOf(minter: JettonMinter, owner: address): JettonWallet {
    return JettonWallet { address: minter.getWalletAddress(owner) };
}

// A separate minter = a separate token. A second call with another adminName gives a "fake USDT".
fun deployToken(admin: Treasury, uri: string): JettonMinter {
    val minter = JettonMinter.fromStorage({
        totalSupply: 0,
        adminAddress: admin.address,
        metadata: buildTestMetadata(uri),
        nextAdminAddress: null,
    });
    val res = minter.sendDeploy(admin.address, { value: grams("10") });
    expect(res).toHaveSuccessfulDeploy({ to: minter.address });
    return minter;
}

fun mintTokens(minter: JettonMinter, admin: Treasury, recipient: address, amount: int) {
    val res = minter.sendMint(admin.address, recipient, amount, grams("0.05"), grams("0.3"));
    expect(res).toHaveSuccessfulTx<MintNewJettons>({ from: admin.address, to: minter.address });
}

fun buildEscrow(d: DealSetup, amount: int, fee: int, jettonMinter: address): Escrow {
    return Escrow.fromStorage({
        state: STATE_INITIALIZING,
        failedTransfers: 0,
        dealId: TEST_DEAL_ID,
        emergencyAt: testing.getNow() + EMERGENCY_DELAY,
        emergencyCap: 0,
        amount,
        fee,
        termsHash: TEST_TERMS_HASH,
        jettonWallet: null,
        parties: EscrowParties {
            customer: d.customer.address,
            executor: d.executor.address,
            feeWallet: d.feeWallet.address,
        }.toCell(),
        authorities: EscrowAuthorities {
            operatorAddress: d.operatorWallet.address,
            arbiter: d.arbiter.address,
            jettonMinter,
        }.toCell(),
    });
}

// Participants and the token, the escrow is NOT deployed yet
fun setupParticipants(amount: int = DEAL_AMOUNT, fee: int = FEE): DealSetup {
    val admin = testing.treasury("usdt-admin");
    val minter = deployToken(admin, "test-usdt");
    val customer = testing.treasury("customer");
    mintTokens(minter, admin, customer.address, CUSTOMER_MINTED);

    var d: DealSetup = {
        escrow: Escrow { address: customer.address },   // temporary, replaced below
        minter,
        admin,
        customer,
        executor: testing.treasury("executor"),
        feeWallet: testing.treasury("fee-wallet"),
        operatorWallet: testing.treasury("operator"),
        arbiter: testing.treasury("arbiter"),
        outsider: testing.treasury("outsider"),
        customerWallet: walletOf(minter, customer.address),
    };
    d.escrow = buildEscrow(d, amount, fee, minter.address);
    return d;
}

// Full setup: the escrow is deployed by the operator and already knows the address of its jetton wallet
fun setupDeal(amount: int = DEAL_AMOUNT, fee: int = FEE): DealSetup {
    val d = setupParticipants(amount, fee);
    val res = d.escrow.sendDeployAndInit(d.operatorWallet.address, DEPLOY_VALUE);
    expect(res).toHaveSuccessfulDeploy({ to: d.escrow.address });
    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);
    return d;
}

// The customer transfers jetton to the escrow. forwardTon = 0 -> no notification (a "silent" deposit).
fun sendDeposit(d: DealSetup, amount: int, forwardTon: int = DEPOSIT_FORWARD_TON): SendResultList {
    return d.customerWallet.sendTransfer(
        d.customer.address,
        grams("0.3"),
        amount,
        d.escrow.address,
        d.customer.address,
        null,
        forwardTon,
        null,
    );
}

fun escrowWallet(d: DealSetup): JettonWallet {
    return walletOf(d.minter, d.escrow.address);
}

fun balanceOf(d: DealSetup, owner: address): coins {
    return walletOf(d.minter, owner).getJettonBalance();
}

fun setupFundedDeal(): DealSetup {
    val d = setupDeal();
    sendDeposit(d, DEAL_AMOUNT);
    expect(d.escrow.state()).toEqual(STATE_FUNDED);
    return d;
}

// Emergency refund: an EXTERNAL message from "outside" the blockchain - no wallet and no GRAM needed by the sender
fun sendEmergency(d: DealSetup): ExternalSendResult {
    return net.sendExternal(net.createExternalMessage(d.escrow.address, EmergencyRefund {}));
}

// "Fast-forwarding time" in the emulator: this many seconds have passed
fun advanceTime(seconds: int) {
    testing.setNow(testing.getNow() + seconds);
}
