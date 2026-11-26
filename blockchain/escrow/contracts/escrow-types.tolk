// AmberShell escrow contract types: storage, incoming messages, error codes, constants.
// Design - documentation site, section "Smart contract".

// ---------------------------------------------------------------------------
// Deal states inside the contract
// ---------------------------------------------------------------------------

const STATE_INITIALIZING = 0      // deployed, waiting for the minter to send the address of its jetton wallet
const STATE_AWAITING_DEPOSIT = 1  // the wallet address is known, waiting for the deposit
const STATE_FUNDED = 2            // deposit received, money locked
const STATE_RELEASED = 3          // paid out to the executor (+ fee)
const STATE_REFUNDED = 4          // refunded to the customer
const STATE_CANCELLED = 5         // cancelled before the deposit (v2): any late deposit returns by itself

// ---------------------------------------------------------------------------
// queryId of outgoing transfers: tells which transfer bounced with an error
// ---------------------------------------------------------------------------

const QUERY_PAYOUT = 1            // payout to the executor
const QUERY_FEE = 2               // platform fee
const QUERY_REFUND = 3            // refund to the customer
const QUERY_DEPOSIT_RETURN = 4    // return of a wrong/extra deposit to the sender
const QUERY_RETURN_TO_CUSTOMER = 5 // return of stuck money to the customer (ReturnToCustomer)
const QUERY_EMERGENCY = 6         // emergency refund to the customer (the platform is not responding)

// Bits in failedTransfers: which transfer bounced with an error (visible to the backend via a get-method)
const FAILED_PAYOUT = 1
const FAILED_FEE = 2
const FAILED_REFUND = 4

// ---------------------------------------------------------------------------
// Gas (in GRAM/TON). The operator attaches it to its messages.
// ---------------------------------------------------------------------------

const TRANSFER_VALUE = 100000000          // 0.1 GRAM per jetton transfer; the excess returns to the sender
const GAS_RESERVE = 20000000              // 0.02 GRAM for processing the escrow message itself
const WALLET_DISCOVERY_VALUE = 50000000   // 0.05 GRAM for requesting the jetton wallet address from the minter

// Emergency reserve: an untouchable GRAM reserve in the contract itself for the emergency refund,
// when the platform is gone and nobody can pay the gas. Checked in InitEscrow.
const EMERGENCY_RESERVE = 150000000       // 0.15 GRAM

// How much GRAM to leave on the contract when the operator withdraws the remaining reserve after the deal closes
const MIN_TON_KEEP = 10000000             // 0.01 GRAM

// Fee cap: at most 1/10 of the deposit (fee x 10 <= amount). Protection against a mistake (or malice) at deploy.
// v3: the fee is stored as an exact amount, not a percentage (the executor receives exactly the
// agreed sum, the customer pays it + 1 %; a percentage of the deposit in whole basis points cannot give exactly 101 / 100 / 1).
const MAX_FEE_DIVISOR = 10

// v3 (SEC-14): the emergency deadline can be pushed back at most one year from the original. Otherwise a stolen operator
// key could move it forever and thereby disable the emergency exit. The contract sets the cap itself in InitEscrow.
const MAX_EMERGENCY_EXTENSION = 365 * 86400

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

enum EscrowError {
    NotOperator = 401             // the message is not from the operator
    NotOperatorOrArbiter = 402    // the message is from neither the operator nor the arbiter
    NotJettonMinter = 403         // the "minter answer" did not come from the minter
    NotJettonWallet = 404         // the "transfer notification" did not come from the escrow's jetton wallet (forgery)
    NotArbiter = 405              // (v3) only the arbiter may replace the operator
    WrongState = 409              // the action is not allowed in the current state
    InvalidParams = 422           // invalid parameters (amount, fee, transfer kind)
    NotEnoughGas = 423            // too little GRAM attached for gas
    TooEarly = 425                // the emergency deadline has not come yet
    InvalidMessage = 0xFFFF       // unknown message
}

// ---------------------------------------------------------------------------
// Storage. There are many addresses (6 x 267 bits), they do not fit into one cell (1023 bits),
// so the parties and the "authorities" live in separate cells.
// ---------------------------------------------------------------------------

// Who the money can go to at all. Nowhere else - this is the main guarantee of the contract.
struct EscrowParties {
    customer: address             // customer: refunds go here
    executor: address             // executor: the payout goes here
    feeWallet: address            // platform fee wallet
}

// Who may give commands, and from whom to accept the answer about the jetton wallet
struct EscrowAuthorities {
    operatorAddress: address             // the platform's hot key (backend)
    arbiter: address              // arbiter (disputes)
    jettonMinter: address         // USDT minter (tUSDT in tests and on testnet)
}

struct EscrowStorage {
    state: uint8
    failedTransfers: uint8        // FAILED_* bits
    dealId: uint128               // deal UUID from the backend: makes the contract address unique
    // Emergency deadline (unix time). After it, if the deal is not closed, anyone can return the money to the customer.
    // The backend sets it at deploy: deploy time + deposit window + work days + 30 days. Moved forward only
    // (ExtendEmergency) and not beyond emergencyCap.
    emergencyAt: uint32
    // (v3, SEC-14) Emergency deadline cap. 0 at deploy; InitEscrow sets emergencyAt + MAX_EMERGENCY_EXTENSION.
    emergencyCap: uint32
    amount: coins                 // the customer's deposit in minimal USDT units (executor amount + fee)
    fee: coins                    // (v3) the exact platform fee; the executor receives amount - fee
    termsHash: uint256            // deal terms fingerprint (SHA-256 from the backend), only stored
    jettonWallet: address?        // the escrow's jetton wallet; null until the minter answers
    parties: Cell<EscrowParties>
    authorities: Cell<EscrowAuthorities>
}

fun EscrowStorage.load(): EscrowStorage {
    return EscrowStorage.fromCell(contract.getData());
}

fun EscrowStorage.save(self) {
    contract.setData(self.toCell());
}

// Fee and payout as integers, no percentages (v3): executor 900 USDT + fee 9 = deposit 909,
// payout 909000000 - 9000000 = 900000000 (exactly 900 USDT).
fun EscrowStorage.feeAmount(self): int {
    return self.fee;
}

fun EscrowStorage.payoutAmount(self): int {
    return self.amount - self.feeAmount();
}

// ---------------------------------------------------------------------------
// Incoming escrow messages (own ones). Jetton messages are in messages.tolk.
// ---------------------------------------------------------------------------

// Operator: "ask the minter for the address of your jetton wallet". Comes together with the deploy.
// Can be repeated while the state is INITIALIZING (if the answer did not arrive for some reason).
struct (0x45530001) InitEscrow {
    queryId: uint64
}

// Operator or arbiter: pay out to the executor (minus the fee)
struct (0x45530002) Release {
    queryId: uint64
}

// Operator or arbiter: return the full amount to the customer
struct (0x45530003) Refund {
    queryId: uint64
}

// Operator: "the deposit arrived without a notification, I checked the balance - treat the deal as funded"
struct (0x45530004) ConfirmDeposit {
    queryId: uint64
}

// Operator: return stuck money to the CUSTOMER (not in the FUNDED state)
struct (0x45530005) ReturnToCustomer {
    queryId: uint64
    amount: coins
}

// Operator: retry a transfer that failed (kind = QUERY_PAYOUT / QUERY_FEE / QUERY_REFUND)
struct (0x45530006) RetryTransfer {
    queryId: uint64
    kind: uint8
}

// Operator or arbiter: move the emergency deadline FORWARD (work deadline extended, dispute opened, revision)
struct (0x45530007) ExtendEmergency {
    queryId: uint64
    newEmergencyAt: uint32
}

// EXTERNAL message (not from a wallet, but from "outside" the blockchain): emergency refund to the customer.
// Costs the sender nothing; gas is paid from the contract's emergency reserve. Anyone can send it,
// but the money goes only to the customer.
struct (0x45530008) EmergencyRefund {}

// Operator: after the deal closes, take the remaining GRAM (the emergency reserve) back to the platform
struct (0x45530009) WithdrawTon {
    queryId: uint64
}

// Operator or arbiter (v2): cancel a deal that has not been funded yet (INITIALIZING / AWAITING_DEPOSIT).
// After the cancel a late deposit with a notification returns by itself, a "silent" one - via ReturnToCustomer
// or, if the platform is gone, via the emergency exit.
struct (0x4553000A) Cancel {
    queryId: uint64
}

// (v3, SEC-14) Arbiter: replace the operator address - e.g. if the operator key was stolen. In any state
// (also in a closed deal: the new operator will withdraw the remaining reserve). The operator cannot replace itself.
struct (0x4553000B) SetOperator {
    queryId: uint64
    newOperator: address
}

// Response of the get_escrow_data get-method: everything about the deal in one call (for the backend mirror).
// Field order as in v2 (the emergency refund page and the watcher rely on it); in v3 emergencyCap is in place of feeBps.
struct EscrowData {
    state: int
    failedTransfers: int
    emergencyAt: int
    dealId: int
    amount: coins
    emergencyCap: int
    feeAmount: coins
    payoutAmount: coins
    termsHash: int
    jettonWallet: address?
    customer: address
    executor: address
    feeWallet: address
    operatorAddress: address
    arbiter: address
    jettonMinter: address
}
