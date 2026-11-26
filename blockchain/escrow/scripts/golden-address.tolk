// Golden escrow addresses for checking the Python backend. Contract version 0.3.0 (v3):
// the v2 (0.2.0) golden values remain in tests/test_escrow_address.py - live v2 escrows are checked against them.
//
//   acton script scripts/golden-address.tolk
//
// Sends nothing and needs no network: only packs the initial data (like Escrow.fromStorage at deploy)
// and prints the contract address and the data cell hash, as well as hashes of operator command bodies (MSG ...). The
// same data sets are in tests/test_escrow_address.py - Python must get exactly the same values to the character. If you
// change the sets here - change them there too.

import "@acton/io"
import "@acton/fmt"
import "@contracts/escrow-types"
import "@wrappers/Escrow.gen"

const CUSTOMER = "kQD4vuNPHDN_vuU4haB0rHzKL8YmAykIQgmTZcPjJXbSNOm_"
const EXECUTOR = "kQAZrIonpqUuEltpD2b0trq6ggYayAFQLr19KnaCbtW_KAnr"
const FEE_WALLET = "kQAqjJHDKsY1rXSQC-pu6nBTWtqlZGeUkoIlmzXuS0yUJg4J"
const ARBITER = "kQDOmgP5nLeWnCIGF7m_zxsDxxSWnQh5YjNjoRqjJV3N5iIl"
const MINTER = "kQDtiEmltj3K-4wetEB8kLLYLCTaPwlsIIEXg2-v93t346XY"

// Edge addresses: all zeros, all ones, masterchain (workchain -1)
const ZEROS = "0:0000000000000000000000000000000000000000000000000000000000000000"
const ONES = "0:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
const MASTER = "-1:5555555555555555555555555555555555555555555555555555555555555555"

fun printCase(name: string, storage: EscrowStorage) {
    val escrow = Escrow.fromStorage(storage);
    val (wc, hash) = escrow.address.getWorkchainAndHash();
    println("CASE {} address={}:{:064x} data_hash={:064x}", name, wc, hash, storage.toCell().hash());
}

fun printMessage(name: string, body: cell) {
    println("MSG {} body_hash={:064x}", name, body.hash());
}

fun parties(customer: string, executor: string, feeWallet: string): Cell<EscrowParties> {
    return EscrowParties {
        customer: parseAddress(customer),
        executor: parseAddress(executor),
        feeWallet: parseAddress(feeWallet),
    }.toCell();
}

fun authorities(operatorAddr: string, arbiter: string, minter: string): Cell<EscrowAuthorities> {
    return EscrowAuthorities {
        operatorAddress: parseAddress(operatorAddr),
        arbiter: parseAddress(arbiter),
        jettonMinter: parseAddress(minter),
    }.toCell();
}

fun main() {
    // A - a regular deal, as at deploy on "Accept response": executor 900, fee 9, deposit 909, dealId from a UUID
    printCase("A", {
        state: STATE_INITIALIZING,
        failedTransfers: 0,
        dealId: 0x3f2a9c1e7b4d4e0f9a8b6c5d4e3f2a1b,
        emergencyAt: 1798761600,
        emergencyCap: 0,
        amount: 909000000,
        fee: 9000000,
        termsHash: 0x9a8862d2edb671c3b753af7186afd09a973ad88a7089ae223811d56e9cf048c4,
        jettonWallet: null,
        parties: parties(CUSTOMER, EXECUTOR, FEE_WALLET),
        authorities: authorities(CUSTOMER, ARBITER, MINTER),
    });

    // B - minimal values: everything zero, amount 1 min. unit, addresses of zeros
    printCase("B", {
        state: STATE_INITIALIZING,
        failedTransfers: 0,
        dealId: 0,
        emergencyAt: 0,
        emergencyCap: 0,
        amount: 1,
        fee: 0,
        termsHash: 0,
        jettonWallet: null,
        parties: parties(ZEROS, ZEROS, ZEROS),
        authorities: authorities(ZEROS, ZEROS, ZEROS),
    });

    // C - maximum values of every field + a masterchain address
    printCase("C", {
        state: STATE_INITIALIZING,
        failedTransfers: 0,
        dealId: 0xffffffffffffffffffffffffffffffff,
        emergencyAt: 0xffffffff,
        emergencyCap: 0xffffffff,
        amount: 0xffffffffffffffffffffffffffffff,
        fee: 0xffffffffffffffffffffffffffffff,
        termsHash: 0xffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff,
        jettonWallet: null,
        parties: parties(ONES, ONES, MASTER),
        authorities: authorities(MASTER, ONES, ONES),
    });

    // D - fields that are empty at deploy are filled (state, flags, jettonWallet) - checks their packing
    printCase("D", {
        state: STATE_CANCELLED,
        failedTransfers: 7,
        dealId: 4,
        emergencyAt: 1800000000,
        emergencyCap: 1831536000,
        amount: 123456789,
        fee: 1234567,
        termsHash: 0x0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20,
        jettonWallet: parseAddress(MINTER),
        parties: parties(EXECUTOR, FEE_WALLET, CUSTOMER),
        authorities: authorities(ARBITER, MINTER, EXECUTOR),
    });

    // Operator commands: message body = opcode (32 bits) + fields. Python must build them the same way.
    printMessage("InitEscrow", InitEscrow { queryId: 0 }.toCell());
    printMessage("InitEscrow_max", InitEscrow { queryId: 0xffffffffffffffff }.toCell());
    printMessage("Release", Release { queryId: 1 }.toCell());
    printMessage("Refund", Refund { queryId: 2 }.toCell());
    printMessage("Cancel", Cancel { queryId: 3 }.toCell());
    printMessage("WithdrawTon", WithdrawTon { queryId: 4 }.toCell());
    printMessage("ExtendEmergency", ExtendEmergency { queryId: 5, newEmergencyAt: 1800000000 }.toCell());
    printMessage("ExtendEmergency_max", ExtendEmergency { queryId: 6, newEmergencyAt: 0xffffffff }.toCell());
    // Watcher emergency commands
    printMessage("ConfirmDeposit", ConfirmDeposit { queryId: 7 }.toCell());
    printMessage("ReturnToCustomer", ReturnToCustomer { queryId: 8, amount: 900000000 }.toCell());
    printMessage("ReturnToCustomer_small", ReturnToCustomer { queryId: 9, amount: 1 }.toCell());
    printMessage("ReturnToCustomer_max", ReturnToCustomer { queryId: 10, amount: 0xffffffffffffffffffffffffffffff }.toCell());
    printMessage("RetryTransfer_payout", RetryTransfer { queryId: 11, kind: 1 }.toCell());
    printMessage("RetryTransfer_fee", RetryTransfer { queryId: 12, kind: 2 }.toCell());
    printMessage("RetryTransfer_refund", RetryTransfer { queryId: 13, kind: 3 }.toCell());
    // v3 (SEC-14): the arbiter replaces the operator
    printMessage("SetOperator", SetOperator { queryId: 14, newOperator: parseAddress(ARBITER) }.toCell());
    printMessage("SetOperator_master", SetOperator { queryId: 0xffffffffffffffff, newOperator: parseAddress(MASTER) }.toCell());
}
