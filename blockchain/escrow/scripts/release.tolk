// Payout to the executor (the customer accepted the work): the operator sends Release.
//
//   acton script scripts/release.tolk <escrow address> --fork-net testnet   <- rehearsal
//   acton script scripts/release.tolk <escrow address> --net testnet        <- for real

import "@acton/io"
import "@acton/emulation/network"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"
import "utils/common"

fun main(escrowAddress: address) {
    printMode();
    if (!escrowExists(escrowAddress)) { return; }
    val escrow = Escrow.fromAddress(escrowAddress);
    val state = escrow.state();
    if (state != STATE_FUNDED) {
        println("Release not sent: the escrow is in state {}", stateName(state));
        return;
    }

    val res = escrow.sendRelease(deployerAddress(), 0, { value: OPERATOR_VALUE });
    println(res.waitForTrace());

    printEscrowInfo(escrowAddress);
}
