// Cancel an unpaid deal (v2): the customer changed their mind, the deposit deadline expired, etc.
// After the cancel a late deposit with a notification returns to the sender by itself, without the platform.
//
//   acton script --fork-net testnet scripts/cancel.tolk <escrow address>   <- rehearsal
//   acton script --net testnet --explorer tonviewer scripts/cancel.tolk <escrow address>   <- for real

import "@acton/io"
import "@acton/emulation/network"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"
import "utils/common"

const CANCEL_VALUE = 50000000   // 0.05 GRAM for the command gas; the unspent part stays on the contract

fun main(escrowAddress: address) {
    printMode();
    if (!escrowExists(escrowAddress)) { return; }
    val escrow = Escrow.fromAddress(escrowAddress);
    val state = escrow.state();
    if (state != STATE_INITIALIZING && state != STATE_AWAITING_DEPOSIT) {
        println("Cancel not sent: only an unpaid deal can be cancelled, but the escrow is in state {}",
            stateName(state));
        return;
    }

    val res = escrow.sendCancel(deployerAddress(), 0, { value: CANCEL_VALUE });
    println(res.waitForTrace());

    printEscrowInfo(escrowAddress);
}
