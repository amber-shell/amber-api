// Deploy the escrow of one test deal: what the backend does on "Accept response".
//
//   acton script scripts/deploy.tolk <dealId> <emergencyDelaySeconds> --fork-net testnet   <- rehearsal
//   acton script scripts/deploy.tolk <dealId> <emergencyDelaySeconds> --net testnet        <- for real
//
// dealId - any number; different dealIds -> different escrow addresses (one per test deal).
// emergencyDelaySeconds - how many seconds after the deploy the emergency exit opens.
//   In production: (work days + 30 days) x 86400. To test the emergency exit on testnet - e.g. 600 (10 minutes).

import "@acton/io"
import "@acton/emulation/network"
import "@acton/emulation/scripts"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"
import "@wrappers/escrow-helpers"
import "utils/common"

// v3: the executor receives 900 tUSDT, the 1 % fee on top = 9, the customer deposits 909
const DEAL_AMOUNT = 909000000   // deposit
const DEAL_FEE = 9000000        // fee - an exact amount
// Test terms fingerprint (in production - the deal terms_hash from the DB)
const TEST_TERMS_HASH = 0x9a8862d2edb671c3b753af7186afd09a973ad88a7089ae223811d56e9cf048c4

fun main(dealId: int, emergencyDelaySeconds: int) {
    printMode();
    val deployer = deployerAddress();

    val escrow = Escrow.fromStorage({
        state: STATE_INITIALIZING,
        failedTransfers: 0,
        dealId,
        emergencyAt: blockchain.now() + emergencyDelaySeconds,
        emergencyCap: 0,                 // the contract sets the cap itself in InitEscrow (SEC-14)
        amount: DEAL_AMOUNT,
        fee: DEAL_FEE,
        termsHash: TEST_TERMS_HASH,
        jettonWallet: null,
        parties: EscrowParties {
            customer: deployer,
            executor: executorAddress(),
            feeWallet: feeWalletAddress(),
        }.toCell(),
        authorities: EscrowAuthorities {
            operatorAddress: deployer,
            arbiter: arbiterAddress(),
            jettonMinter: minterAddress(),
        }.toCell(),
    });

    println("Escrow address (computed in advance): {}", escrow.address);
    if (scripts.isContractDeployed(escrow.address)) {
        println("This escrow is already deployed - use another dealId");
        printEscrowInfo(escrow.address);
        return;
    }

    val res = escrow.sendDeployAndInit(deployer, DEPLOY_VALUE);
    // Wait for the whole chain: deploy -> minter request (TEP-89) -> minter answer -> AWAITING_DEPOSIT
    println(res.waitForTrace());

    printEscrowInfo(escrow.address);
}
