// Escrow state and participant balances. Reads only, sends nothing.
//
//   acton script scripts/info.tolk <escrow address> --fork-net testnet

import "utils/common"

fun main(escrowAddress: address) {
    printEscrowInfo(escrowAddress);
}
