// Withdraw the remaining emergency reserve (GRAM) from a closed escrow back to the operator.
//
//   acton script scripts/withdraw-ton.tolk <escrow address> --fork-net testnet   <- rehearsal
//   acton script scripts/withdraw-ton.tolk <escrow address> --net testnet        <- for real

import "@acton/io"
import "@acton/emulation/network"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"
import "utils/common"

const WITHDRAW_VALUE = 50000000   // 0.05 GRAM for the command gas; returns together with the remainder

fun main(escrowAddress: address) {
    printMode();
    if (!escrowExists(escrowAddress)) { return; }
    val escrow = Escrow.fromAddress(escrowAddress);
    val state = escrow.state();
    // In a cancelled escrow (v2) the contract itself keeps 0.15 GRAM - the reserve for one emergency refund
    if (state != STATE_RELEASED && state != STATE_REFUNDED && state != STATE_CANCELLED) {
        println("WithdrawTon not sent: the deal is not closed, state {}", stateName(state));
        return;
    }

    val res = escrow.sendWithdrawTon(deployerAddress(), 0, { value: WITHDRAW_VALUE });
    println(res.waitForTrace());

    printEscrowInfo(escrowAddress);
}
