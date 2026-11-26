// SEC-14 / OPS-05: replacing the operator key in an escrow with the ARBITER key (contract 0.3.0, SetOperator message).
// Scenario "the operator key was stolen": the arbiter rewrites the operator to a new wallet in every open escrow -
// the old (stolen) key loses control over the escrow. The money recipients (customer, executor, fee) do not change.
// 0.2.0 escrows do not know SetOperator (they have to be taken to a payout or refund).
//
//   acton script --fork-net testnet scripts/set-operator.tolk <escrow address> <new operator>   <- rehearsal
//   acton script --net testnet --explorer tonviewer scripts/set-operator.tolk <escrow address> <new operator>
//
// The sender is the `arbiter` wallet from wallets.toml (on mainnet the arbiter is a multisig, SEC-05: there the command
// is signed by the multisig owners, this script is a message template). In bulk - one call per open 0.3.0 escrow.

import "@acton/io"
import "@acton/emulation/network"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"
import "utils/common"

const SET_OPERATOR_VALUE = 50000000   // 0.05 GRAM for gas; if the escrow rejects it, the message bounces and returns the GRAM
const V3_MIN_CAP = 1000000000         // in 0.3.0 the emergencyCap field is unix time; in 0.2.0 feeBps (<= 1000) is in its place

fun main(escrowAddress: address, newOperator: address) {
    printMode();
    if (!escrowExists(escrowAddress)) { return; }
    val escrow = Escrow.fromAddress(escrowAddress);
    val data = escrow.getEscrowData();
    if (data.emergencyCap < V3_MIN_CAP) {
        println("SetOperator not sent: escrow version 0.2.0 (it has no operator replacement)");
        return;
    }
    val arbiter = arbiterAddress();
    if (data.arbiter != arbiter) {
        println("SetOperator not sent: this escrow's arbiter is {}, but the script key is {}", data.arbiter, arbiter);
        return;
    }
    if (data.operatorAddress == newOperator) {
        println("The operator is already {} - nothing to do", newOperator);
        return;
    }
    println("current escrow operator: {}", data.operatorAddress);
    println("new operator:            {}", newOperator);

    val res = escrow.sendSetOperator(arbiter, 0, newOperator, { value: SET_OPERATOR_VALUE });
    println(res.waitForTrace());

    val after = escrow.getEscrowData();
    if (after.operatorAddress == newOperator) {
        println("DONE: the operator of escrow {} is now {}", escrowAddress, after.operatorAddress);
    } else {
        println("NOT CHANGED: the escrow operator is still {} - check the trace above", after.operatorAddress);
    }
}
