// ONLY for testing the watcher: a "silent" transfer - the customer (deployer) sends tUSDT to the escrow address WITHOUT
// gas for the notification (forward_ton_amount = 0), like a manual transfer or an exchange withdrawal. The money lands in
// the escrow's USDT wallet, and the escrow itself does not learn about it. Then the backend watcher must notice it:
//   - the escrow awaits a deposit, the amount is exactly right -> ConfirmDeposit -> "Funded";
//   - the escrow awaits a deposit, the amount is wrong -> ReturnToCustomer (everything back to the customer);
//   - a cancelled / refunded escrow -> ReturnToCustomer;
//   - a released escrow -> an incident in Control, the owner decides.
// The amount is in minimal units (1 USDT = 1000000). The escrow state is intentionally not checked: the script is
// needed for closed escrows too.
//
//   acton script --fork-net testnet scripts/silent-deposit.tolk <escrow address> <amount>   <- rehearsal
//   acton script --net testnet --explorer tonviewer scripts/silent-deposit.tolk <escrow address> <amount>   <- for real

import "@acton/io"
import "@acton/emulation/network"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"
import "@wrappers/JettonMinter.gen"
import "@wrappers/JettonWallet.gen"
import "@wrappers/jetton-helpers"
import "utils/common"

const SILENT_VALUE = 100000000   // 0.1 GRAM for the transfer itself; the unspent part returns to the customer

fun main(escrowAddress: address, amount: int) {
    printMode();
    if (!escrowExists(escrowAddress)) { return; }
    if (amount <= 0) {
        println("The amount must be greater than zero (in minimal units: 1 USDT = 1000000)");
        return;
    }
    val data = Escrow.fromAddress(escrowAddress).getEscrowData();
    println("Escrow in state {}", stateName(data.state));

    val customer = deployerAddress();
    val minter = JettonMinter.fromAddress(data.jettonMinter);
    val customerWallet = JettonWallet { address: minter.getWalletAddress(customer) };
    printUsdt("customer before the transfer", usdtBalanceOf(minter, customer));
    printUsdt("sending WITHOUT a notification", amount);

    val res = customerWallet.sendTransfer(
        customer, SILENT_VALUE, amount, escrowAddress, customer, null, 0, null,   // 0 - there will be no notification
    );
    println(res.waitForTrace());

    printUsdt("customer after the transfer", usdtBalanceOf(minter, customer));
    printUsdt("in the escrow USDT wallet", usdtBalanceOf(minter, escrowAddress));
    printEscrowInfo(escrowAddress);   // the escrow state must not change
}
