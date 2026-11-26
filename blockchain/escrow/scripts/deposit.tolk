// Customer deposit: a transfer of exactly the amount the escrow expects (as our frontend does).
//
//   acton script scripts/deposit.tolk <escrow address> --fork-net testnet   <- rehearsal
//   acton script scripts/deposit.tolk <escrow address> --net testnet        <- for real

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
    if (data.state != STATE_AWAITING_DEPOSIT) {
        println("Deposit not sent: the escrow is in state {}", stateName(data.state));
        return;
    }

    val customer = deployerAddress();
    val minter = JettonMinter.fromAddress(data.jettonMinter);
    val customerWallet = JettonWallet { address: minter.getWalletAddress(customer) };
    printUsdt("sending", data.amount);

    val res = customerWallet.sendTransfer(
        customer,
        DEPOSIT_VALUE,
        data.amount,
        escrowAddress,
        customer,             // the GRAM change returns to the customer
        null,
        DEPOSIT_FORWARD_TON,  // gas for the escrow notification: without it the escrow will not learn about the deposit
        null,
    );
    println(res.waitForTrace());

    printEscrowInfo(escrowAddress);
}
