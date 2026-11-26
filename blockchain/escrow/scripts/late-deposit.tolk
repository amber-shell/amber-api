// ONLY for testing v2: a "late deposit" - the customer pays into an ALREADY CANCELLED deal
// (the payment was "in flight", a second tab, an exchange withdrawal...). Expected: the escrow returns the money by
// itself, without the operator. The regular deposit.tolk refuses to pay into a cancelled deal - as it should in real life.
//
//   acton script --fork-net testnet scripts/late-deposit.tolk <escrow address>   <- rehearsal
//   acton script --net testnet --explorer tonviewer scripts/late-deposit.tolk <escrow address>   <- for real

import "@acton/io"
import "@acton/emulation/network"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"
import "@wrappers/JettonMinter.gen"
import "@wrappers/JettonWallet.gen"
import "@wrappers/jetton-helpers"
import "utils/common"

fun main(escrowAddress: address) {
    printMode();
    if (!escrowExists(escrowAddress)) { return; }
    val data = Escrow.fromAddress(escrowAddress).getEscrowData();
    if (data.state != STATE_CANCELLED) {
        println("Not sent: the script is only for a cancelled deal, but the escrow is in state {}", stateName(data.state));
        return;
    }

    val customer = deployerAddress();
    val minter = JettonMinter.fromAddress(data.jettonMinter);
    val customerWallet = JettonWallet { address: minter.getWalletAddress(customer) };
    printUsdt("customer before the transfer", usdtBalanceOf(minter, customer));
    printUsdt("sending to the cancelled deal", data.amount);

    val res = customerWallet.sendTransfer(
        customer, DEPOSIT_VALUE, data.amount, escrowAddress, customer, null, DEPOSIT_FORWARD_TON, null,
    );
    println(res.waitForTrace());

    // Expected: escrow 0, the customer has as much as before the transfer
    printEscrowInfo(escrowAddress);
}
