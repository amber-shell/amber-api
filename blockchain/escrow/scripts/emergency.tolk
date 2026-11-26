// Emergency refund: "the platform is dead". An EXTERNAL message - no wallet and no GRAM needed by the sender,
// gas is paid from the contract's emergency reserve. This is exactly what the emergency refund page does.
//
//   acton script scripts/emergency.tolk <escrow address> --fork-net testnet   <- rehearsal
//   acton script scripts/emergency.tolk <escrow address> --net testnet        <- for real

import "@acton/io"
import "@acton/emulation/network"
import "@acton/emulation/scripts"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"
import "utils/common"

fun main(escrowAddress: address) {
    printMode();
    if (!escrowExists(escrowAddress)) { return; }
    val data = Escrow.fromAddress(escrowAddress).getEscrowData();
    if (data.state != STATE_AWAITING_DEPOSIT && data.state != STATE_FUNDED && data.state != STATE_CANCELLED) {
        println("Emergency refund impossible: the escrow is in state {}", stateName(data.state));
        return;
    }
    if (data.jettonWallet == null) {
        println("Emergency refund impossible: the escrow does not know its jetton wallet address (no deposit could have arrived)");
        return;
    }
    val now = blockchain.now();
    if (now < data.emergencyAt) {
        println("Too early: the emergency exit opens in {} sec (the contract would reject the message anyway)",
            data.emergencyAt - now);
        return;
    }

    val res = net.sendExternal(net.createExternalMessage(escrowAddress, EmergencyRefund {}));
    val trace = res.waitForTrace();
    if (trace == null) {
        println("Transaction not found: the contract rejected the message or the network has not processed it yet");
    } else {
        println(trace);
    }

    printEscrowInfo(escrowAddress);
}
