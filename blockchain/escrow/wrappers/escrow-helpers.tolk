// Manual additions to the auto-generated Escrow.gen.tolk wrapper (it must not be edited by hand).

import "@acton/emulation/network"
import "@contracts/escrow-types"
import "Escrow.gen"

// Deploy + InitEscrow in one message: what the backend (operator) does on "Accept response".
// The generated .deploy() sends an empty message, but the escrow must immediately request the jetton wallet address.
fun Escrow.sendDeployAndInit(self, from: address, value: coins): SendResultList {
    val outMessage = createMessage({
        bounce: false,
        value,
        dest: {
            workchain: self.address.getWorkchain(),
            stateInit: self.stateInit!,
            toShard: self.toShard,
        },
        body: InitEscrow { queryId: 0 },
    });
    return net.send(from, outMessage);
}
