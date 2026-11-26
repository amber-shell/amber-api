// Full deal rehearsal in one run - ONLY emulation on a testnet fork, nothing is sent to the network.
// The separate scripts (deposit, release...) work with an already deployed escrow, while here everything at once:
// deploy -> deposit -> outcome. Needed to make sure, before spending real GRAM, that the whole chain works
// with the real tUSDT minter and the real deployer wallet.
//
//   acton script --fork-net testnet scripts/rehearsal.tolk <outcome>
//   outcome: 1 - payout to the executor, 2 - refund to the customer, 3 - emergency refund (time is "fast-forwarded"),
//            4 - cancel before the deposit, then a late deposit returns by itself (v2)

import "@acton/io"
import "@acton/emulation/network"
import "@acton/emulation/scripts"
import "@acton/emulation/testing"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"
import "@wrappers/escrow-helpers"
import "@wrappers/JettonMinter.gen"
import "@wrappers/JettonWallet.gen"
import "@wrappers/jetton-helpers"
import "utils/common"

const EMERGENCY_DELAY = 50 * 86400   // a 20-day deal + 30 days of margin

fun main(outcome: int) {
    if (net.isBroadcasting()) {
        println("rehearsal.tolk is for rehearsal only, run it without --net");
        return;
    }
    printMode();
    val deployer = deployerAddress();

    // 1. Deploy
    val escrow = Escrow.fromStorage({
        state: STATE_INITIALIZING,
        failedTransfers: 0,
        dealId: 0xdeadbeef + outcome,
        emergencyAt: blockchain.now() + EMERGENCY_DELAY,
        emergencyCap: 0,
        amount: 909000000,               // v3: 900 to the executor + 9 fee
        fee: 9000000,
        termsHash: 0,
        jettonWallet: null,
        parties: EscrowParties {
            customer: deployer,
            executor: executorAddress(),
            feeWallet: feeWalletAddress(),
        }.toCell(),
        authorities: EscrowAuthorities {
            operatorAddress: deployer,
            arbiter: arbiterAddress(),
            jettonMinter: minterAddress(),
        }.toCell(),
    });
    println("== 1. Deploy ==");
    println(escrow.sendDeployAndInit(deployer, DEPLOY_VALUE));

    // 2. (Outcome 4) The deal was cancelled before the deposit arrived
    if (outcome == 4) {
        println("== 2a. Cancel before the deposit (Cancel) ==");
        println(escrow.sendCancel(deployer, 0, { value: 50000000 }));
        printEscrowInfo(escrow.address);
    }

    // 2. Deposit
    val minter = JettonMinter.fromAddress(minterAddress());
    val customerWallet = JettonWallet { address: minter.getWalletAddress(deployer) };
    println(outcome == 4 ? "== 2. Late deposit into the cancelled deal (must return by itself) ==" : "== 2. Deposit ==");
    println(customerWallet.sendTransfer(
        deployer, DEPOSIT_VALUE, 909000000, escrow.address, deployer, null, DEPOSIT_FORWARD_TON, null,
    ));
    printEscrowInfo(escrow.address);

    // 3. Outcome
    if (outcome == 4) {
        println("== 3. Nothing to do: the escrow returned the money by itself ==");
    } else if (outcome == 1) {
        println("== 3. Payout to the executor (Release) ==");
        println(escrow.sendRelease(deployer, 0, { value: OPERATOR_VALUE }));
    } else if (outcome == 2) {
        println("== 3. Refund to the customer (Refund) ==");
        println(escrow.sendRefund(deployer, 0, { value: OPERATOR_VALUE }));
    } else {
        println("== 3. Emergency refund: '50 days passed, the platform is silent' ==");
        testing.setNow(blockchain.now() + EMERGENCY_DELAY);
        val res = net.sendExternal(net.createExternalMessage(escrow.address, EmergencyRefund {}));
        println(res.unwrap());
    }
    printEscrowInfo(escrow.address);

    // 4. The remaining reserve - to the operator
    // A cancelled escrow keeps the full reserve for one emergency refund (0.15 GRAM), a closed one - 0.01
    println("== 4. Withdraw the remaining emergency reserve (WithdrawTon) ==");
    println(escrow.sendWithdrawTon(deployer, 0, { value: 50000000 }));
    println("  GRAM on the contract after WithdrawTon: {:gram}", scripts.fetchAccountBalance(escrow.address));
}
