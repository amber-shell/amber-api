// AmberShell escrow contract: one contract per deal.
//
// The customer deposits USDT, and from then on the money can only go to the executor (with the platform fee) or back
// to the customer. Decisions are made by the operator (the platform backend) or the arbiter, but they cannot send the
// money to anyone else - there is no such code here.
//
// The contract knows only about money. "Started", "submitted work", "revision", "dispute" live in the backend.
// Design and rationale - documentation site, section "Smart contract".
//
// Emergency exit: if the platform is gone and the deal is not closed by the emergency deadline (emergencyAt),
// anyone can send an EXTERNAL EmergencyRefund message, and the money goes to the customer.
// The gas for it is paid from the emergency GRAM reserve the platform puts into the contract at creation.
//
// v2: the Cancel command closes an unpaid deal (state CANCELLED), so that a late deposit
// into a cancelled deal returns by itself, even if the platform no longer exists.
//
// v3: the fee is an exact amount (the executor receives exactly the agreed sum, the customer pays sum + fee);
// a cap on moving the emergency deadline and operator replacement by the arbiter (SEC-14).

import "@stdlib/gas-payments"
import "escrow-types"
import "messages"

contract Escrow {
    author: "AmberShell"
    version: "0.3.0"
    description: "AmberShell per-deal USDT escrow"
    storage: EscrowStorage
    incomingMessages: EscrowIncoming
}

type EscrowIncoming =
    | InitEscrow
    | ResponseWalletAddress
    | TransferNotificationForRecipient
    | Release
    | Refund
    | ConfirmDeposit
    | ReturnToCustomer
    | RetryTransfer
    | ExtendEmergency
    | WithdrawTon
    | Cancel
    | SetOperator

// Empty forward payload for a jetton transfer: bit 0 = "the payload is right here, and it is empty"
fun emptyForwardPayload(): slice {
    return beginCell().storeUint(0, 1).endCell().beginParse();
}

// Ask the escrow's jetton wallet to transfer jetton. This is the only way the escrow moves money.
// excessesTo - who gets the unspent gas back (whoever paid for it).
fun sendJettons(jettonWallet: address, queryId: int, amount: int, recipient: address, excessesTo: address) {
    val transferMsg = createMessage({
        bounce: BounceMode.Only256BitsOfBody,   // on error opcode + queryId come back -> we know which transfer it was
        value: TRANSFER_VALUE,
        dest: jettonWallet,
        body: AskToTransfer {
            queryId,
            jettonAmount: amount,
            transferRecipient: recipient,
            sendExcessesTo: excessesTo,
            customPayload: null,
            forwardTonAmount: 0,                 // no notification to the recipient: not needed
            forwardPayload: emptyForwardPayload(),
        },
    });
    transferMsg.send(SEND_MODE_PAY_FEES_SEPARATELY | SEND_MODE_BOUNCE_ON_ACTION_FAIL);
}

fun assertOperator(sender: address, authorities: EscrowAuthorities) {
    assert (sender == authorities.operatorAddress) throw EscrowError.NotOperator;
}

fun assertOperatorOrArbiter(sender: address, authorities: EscrowAuthorities) {
    assert (sender == authorities.operatorAddress || sender == authorities.arbiter)
        throw EscrowError.NotOperatorOrArbiter;
}

fun onInternalMessage(in: InMessage) {
    val msg = lazy EscrowIncoming.fromSlice(in.body);

    match (msg) {
        // 1. Deploy. The operator asks: "get the address of your jetton wallet from the minter".
        InitEscrow => {
            var storage = lazy EscrowStorage.load();
            val authorities = storage.authorities.load();
            assertOperator(in.senderAddress, authorities);
            assert (storage.state == STATE_INITIALIZING) throw EscrowError.WrongState;
            assert (storage.amount > 0 && storage.fee * MAX_FEE_DIVISOR <= storage.amount) throw EscrowError.InvalidParams;
            assert (storage.emergencyAt > blockchain.now()) throw EscrowError.InvalidParams;
            // Emergency reserve: after the minter request a reserve for the emergency refund must stay on the contract
            assert (contract.getOriginalBalance() >= WALLET_DISCOVERY_VALUE + EMERGENCY_RESERVE + GAS_RESERVE)
                throw EscrowError.NotEnoughGas;

            // (v3) The emergency deadline cap is computed from the original deadline, once. A repeated InitEscrow (the minter did
            // not answer) does not raise the cap, even if the deadline has already been moved.
            if (storage.emergencyCap == 0) {
                storage.emergencyCap = storage.emergencyAt + MAX_EMERGENCY_EXTENSION;
                storage.save();
            }

            val requestMsg = createMessage({
                bounce: BounceMode.Only256BitsOfBody,
                value: WALLET_DISCOVERY_VALUE,
                dest: authorities.jettonMinter,
                body: RequestWalletAddress {
                    queryId: msg.queryId,
                    ownerAddress: contract.getAddress(),
                    includeOwnerAddress: false,
                },
            });
            requestMsg.send(SEND_MODE_PAY_FEES_SEPARATELY | SEND_MODE_BOUNCE_ON_ACTION_FAIL);
        }

        // 2. The minter answered with the address. Trust ONLY the minter: its address is baked into the contract.
        ResponseWalletAddress => {
            var storage = lazy EscrowStorage.load();
            val authorities = storage.authorities.load();
            assert (in.senderAddress == authorities.jettonMinter) throw EscrowError.NotJettonMinter;
            assert (msg.jettonWalletAddress != null) throw EscrowError.InvalidParams;

            if (storage.state == STATE_INITIALIZING) {
                storage.jettonWallet = msg.jettonWalletAddress;
                storage.state = STATE_AWAITING_DEPOSIT;
            } else if (storage.state == STATE_CANCELLED && storage.jettonWallet == null) {
                // The deal was cancelled before the minter answered. The escrow stays cancelled but stores the address of its
                // wallet: without it nobody could return a late "silent" deposit.
                storage.jettonWallet = msg.jettonWalletAddress;
            } else {
                throw EscrowError.WrongState;
            }
            storage.save();
        }

        // 3. "You received jetton". A genuine notification can come only from the escrow's jetton wallet.
        TransferNotificationForRecipient => {
            var storage = lazy EscrowStorage.load();
            val myWallet = storage.jettonWallet;
            // Forgery: anyone can send such a message, but not on behalf of our jetton wallet
            assert (myWallet != null && in.senderAddress == myWallet) throw EscrowError.NotJettonWallet;

            if (storage.state == STATE_AWAITING_DEPOSIT && msg.jettonAmount == storage.amount) {
                storage.state = STATE_FUNDED;
                storage.save();
                return;
            }

            // Wrong amount or an extra deposit -> return to the sender. Gas for the return is taken ONLY from what
            // came with the notification (mode 64): so an attacker cannot drain the escrow's GRAM with small transfers.
            // If the gas is not enough, the transfer fails, the money stays on the escrow's jetton wallet, and the operator
            // returns it to the customer via ReturnToCustomer.
            val parties = storage.parties.load();
            val recipient = msg.transferInitiator != null ? msg.transferInitiator! : parties.customer;
            val returnMsg = createMessage({
                bounce: BounceMode.Only256BitsOfBody,
                value: 0,
                dest: myWallet!,
                body: AskToTransfer {
                    queryId: QUERY_DEPOSIT_RETURN,
                    jettonAmount: msg.jettonAmount,
                    transferRecipient: recipient,
                    sendExcessesTo: recipient,
                    customPayload: null,
                    forwardTonAmount: 0,
                    forwardPayload: emptyForwardPayload(),
                },
            });
            returnMsg.send(SEND_MODE_CARRY_ALL_REMAINING_MESSAGE_VALUE);
        }

        // 4. Payout to the executor: amount - fee to the executor, the fee to the platform.
        Release => {
            var storage = lazy EscrowStorage.load();
            val authorities = storage.authorities.load();
            assertOperatorOrArbiter(in.senderAddress, authorities);
            assert (storage.state == STATE_FUNDED) throw EscrowError.WrongState;
            assert (in.valueCoins >= 2 * TRANSFER_VALUE + GAS_RESERVE) throw EscrowError.NotEnoughGas;

            val parties = storage.parties.load();
            val fee = storage.feeAmount();
            sendJettons(storage.jettonWallet!, QUERY_PAYOUT, storage.payoutAmount(), parties.executor, in.senderAddress);
            if (fee > 0) {
                sendJettons(storage.jettonWallet!, QUERY_FEE, fee, parties.feeWallet, in.senderAddress);
            }

            storage.state = STATE_RELEASED;
            storage.failedTransfers = 0;
            storage.save();
        }

        // 5. Refund of the full amount to the customer (no fee).
        Refund => {
            var storage = lazy EscrowStorage.load();
            val authorities = storage.authorities.load();
            assertOperatorOrArbiter(in.senderAddress, authorities);
            assert (storage.state == STATE_FUNDED) throw EscrowError.WrongState;
            assert (in.valueCoins >= TRANSFER_VALUE + GAS_RESERVE) throw EscrowError.NotEnoughGas;

            val parties = storage.parties.load();
            sendJettons(storage.jettonWallet!, QUERY_REFUND, storage.amount, parties.customer, in.senderAddress);

            storage.state = STATE_REFUNDED;
            storage.failedTransfers = 0;
            storage.save();
        }

        // 6. The deposit arrived "silently" (no notification). The backend checked the escrow jetton wallet balance itself.
        // If the operator lies, no money appears from it: the payout will hit an empty wallet and fail.
        ConfirmDeposit => {
            var storage = lazy EscrowStorage.load();
            val authorities = storage.authorities.load();
            assertOperator(in.senderAddress, authorities);
            assert (storage.state == STATE_AWAITING_DEPOSIT) throw EscrowError.WrongState;

            storage.state = STATE_FUNDED;
            storage.save();
        }

        // 7. Return stuck money to the customer: a "silent" deposit of the wrong amount, an extra transfer, etc.
        // Only to the customer and only outside FUNDED (in a funded deal money is moved by Release/Refund).
        ReturnToCustomer => {
            val storage = lazy EscrowStorage.load();
            val authorities = storage.authorities.load();
            assertOperator(in.senderAddress, authorities);
            assert (storage.state != STATE_FUNDED && storage.jettonWallet != null) throw EscrowError.WrongState;
            assert (msg.amount > 0) throw EscrowError.InvalidParams;
            assert (in.valueCoins >= TRANSFER_VALUE + GAS_RESERVE) throw EscrowError.NotEnoughGas;

            val parties = storage.parties.load();
            sendJettons(storage.jettonWallet!, QUERY_RETURN_TO_CUSTOMER, msg.amount, parties.customer, in.senderAddress);
        }

        // 8. Retry a transfer that failed. Same recipient, same amount - set by the contract,
        // not by the operator. No double payout: if the money already left, it is not on the escrow's wallet.
        RetryTransfer => {
            var storage = lazy EscrowStorage.load();
            val authorities = storage.authorities.load();
            assertOperator(in.senderAddress, authorities);
            assert (in.valueCoins >= TRANSFER_VALUE + GAS_RESERVE) throw EscrowError.NotEnoughGas;

            val parties = storage.parties.load();
            if (msg.kind == QUERY_PAYOUT) {
                assert (storage.state == STATE_RELEASED) throw EscrowError.WrongState;
                sendJettons(storage.jettonWallet!, QUERY_PAYOUT, storage.payoutAmount(), parties.executor, in.senderAddress);
                storage.failedTransfers &= ~FAILED_PAYOUT;
            } else if (msg.kind == QUERY_FEE) {
                assert (storage.state == STATE_RELEASED) throw EscrowError.WrongState;
                assert (storage.feeAmount() > 0) throw EscrowError.InvalidParams;
                sendJettons(storage.jettonWallet!, QUERY_FEE, storage.feeAmount(), parties.feeWallet, in.senderAddress);
                storage.failedTransfers &= ~FAILED_FEE;
            } else if (msg.kind == QUERY_REFUND) {
                assert (storage.state == STATE_REFUNDED) throw EscrowError.WrongState;
                sendJettons(storage.jettonWallet!, QUERY_REFUND, storage.amount, parties.customer, in.senderAddress);
                storage.failedTransfers &= ~FAILED_REFUND;
            } else {
                throw EscrowError.InvalidParams;
            }
            storage.save();
        }

        // 9. Move the emergency deadline FORWARD. Needed when a deal legitimately takes longer: the work deadline was extended,
        // the work returned for revision, a dispute opened. Nobody can shorten the deadline - this protects the customer.
        // (v3) And not beyond the cap: a stolen key cannot push the emergency exit back forever.
        // Before InitEscrow the cap is 0 - moving is impossible (the deal does not even know its wallet yet).
        ExtendEmergency => {
            var storage = lazy EscrowStorage.load();
            val authorities = storage.authorities.load();
            assertOperatorOrArbiter(in.senderAddress, authorities);
            assert (storage.state <= STATE_FUNDED) throw EscrowError.WrongState;   // the deal is not closed yet
            assert (msg.newEmergencyAt > storage.emergencyAt) throw EscrowError.InvalidParams;
            assert (msg.newEmergencyAt <= storage.emergencyCap) throw EscrowError.InvalidParams;

            storage.emergencyAt = msg.newEmergencyAt;
            storage.save();
        }

        // 10. After the deal is closed, return the remaining GRAM (the unused emergency reserve) to the platform.
        // GRAM only: USDT cannot be moved with this message.
        WithdrawTon => {
            val storage = lazy EscrowStorage.load();
            val authorities = storage.authorities.load();
            assertOperator(in.senderAddress, authorities);
            assert (storage.state == STATE_RELEASED || storage.state == STATE_REFUNDED
                    || storage.state == STATE_CANCELLED) throw EscrowError.WrongState;

            // A closed deal: keep a little for storage rent, the rest goes to the operator.
            // A cancelled one (v2): a "silent" late deposit may still arrive, and the platform may be gone by then -
            // so a full emergency reserve for one emergency refund is kept.
            val keep = storage.state == STATE_CANCELLED ? EMERGENCY_RESERVE : MIN_TON_KEEP;
            reserveGramsOnBalance(keep, RESERVE_MODE_AT_MOST);
            val withdrawMsg = createMessage({
                bounce: BounceMode.NoBounce,
                value: 0,
                dest: authorities.operatorAddress,
            });
            withdrawMsg.send(SEND_MODE_CARRY_ALL_BALANCE);
        }

        // 11. (v2) Cancel an unpaid deal: the customer changed their mind, the deposit deadline expired, etc.
        // The escrow closes, and any late deposit with a notification returns by itself (the "wrong amount or
        // extra deposit" branch in item 3) - without the platform. If the deposit arrived before the cancel,
        // the escrow is already FUNDED: the cancel is rejected, and the backend does a Refund.
        Cancel => {
            var storage = lazy EscrowStorage.load();
            val authorities = storage.authorities.load();
            assertOperatorOrArbiter(in.senderAddress, authorities);
            assert (storage.state == STATE_INITIALIZING || storage.state == STATE_AWAITING_DEPOSIT)
                throw EscrowError.WrongState;

            storage.state = STATE_CANCELLED;
            storage.save();
        }

        // 12. (v3, SEC-14) The arbiter replaces the operator - e.g. the operator key was stolen. The money recipients do not
        // change: they are in parties and immutable. The new operator gets the same rights, the old one loses them.
        SetOperator => {
            var storage = lazy EscrowStorage.load();
            var authorities = storage.authorities.load();
            assert (in.senderAddress == authorities.arbiter) throw EscrowError.NotArbiter;

            authorities.operatorAddress = msg.newOperator;
            storage.authorities = authorities.toCell();
            storage.save();
        }

        else => {
            // An empty message = just a GRAM top-up for gas, that is allowed. Anything else is an error.
            assert (in.body.isEmpty()) throw EscrowError.InvalidMessage;
        }
    }
}

// A message bounced with an error. We care only about jetton transfers (AskToTransfer)
// bounced from our jetton wallet: mark which transfer failed so it can be retried.
fun onBouncedMessage(in: InMessageBounced) {
    var storage = lazy EscrowStorage.load();
    val myWallet = storage.jettonWallet;
    if (myWallet == null || in.senderAddress != myWallet) {
        return;   // e.g. the minter request bounced: the operator just repeats InitEscrow
    }

    in.bouncedBody.skipBouncedPrefix();
    val opcode = in.bouncedBody.loadUint(32);
    if (opcode != 0x0f8a7ea5) {   // AskToTransfer
        return;
    }
    val queryId = in.bouncedBody.loadUint(64);

    if (queryId == QUERY_PAYOUT) {
        storage.failedTransfers |= FAILED_PAYOUT;
    } else if (queryId == QUERY_FEE) {
        storage.failedTransfers |= FAILED_FEE;
    } else if (queryId == QUERY_REFUND || queryId == QUERY_EMERGENCY) {
        storage.failedTransfers |= FAILED_REFUND;   // an emergency refund is also a refund to the customer
    } else {
        return;   // deposit return / ReturnToCustomer: the money stayed on the wallet, the operator will retry
    }
    storage.save();
}

// EMERGENCY REFUND (external message). There is no platform - gas is paid from the contract's emergency reserve.
//
// Order matters. Before acceptExternalMessage() the contract pays nothing: if any check below fails,
// the message is simply dropped and the reserve is not spent. So spamming such messages is useless.
// After a successful refund the state becomes REFUNDED, and repeated messages are dropped too.
fun onExternalMessage(inMsg: slice) {
    // Explicitly check the EmergencyRefund opcode: the wrong message -> exception -> the message is dropped
    assert (inMsg.loadUint(32) == 0x45530008) throw EscrowError.InvalidMessage;
    var storage = lazy EscrowStorage.load();

    // The deal is not closed. A closed one is not touched, otherwise a stuck payout could be taken from the executor.
    // A cancelled one (v2) is allowed: it may hold the customer's "silent" late deposit.
    assert (storage.state == STATE_AWAITING_DEPOSIT || storage.state == STATE_FUNDED
            || storage.state == STATE_CANCELLED) throw EscrowError.WrongState;
    // An escrow cancelled before the minter answered does not know its wallet - nothing to return. Checked BEFORE accept,
    // otherwise the code would fail after paying for gas, and repeated messages could drain the reserve.
    assert (storage.jettonWallet != null) throw EscrowError.WrongState;
    assert (blockchain.now() >= storage.emergencyAt) throw EscrowError.TooEarly;
    // The reserve is enough for the transfer - otherwise do not accept, so it is not wasted
    assert (contract.getOriginalBalance() >= TRANSFER_VALUE + GAS_RESERVE) throw EscrowError.NotEnoughGas;

    acceptExternalMessage();   // from this point the contract pays the gas

    // Return the deal amount. In AWAITING this covers a deposit that arrived "silently";
    // if there is no money at all, the transfer just fails, and the deal closes (a late deposit returns by itself).
    val parties = storage.parties.load();
    sendJettons(storage.jettonWallet!, QUERY_EMERGENCY, storage.amount, parties.customer, parties.customer);

    storage.state = STATE_REFUNDED;
    storage.failedTransfers = 0;
    storage.save();
}

// Everything about the deal in one call: the backend mirror reads this and shows the user the truth from the blockchain
get fun get_escrow_data(): EscrowData {
    val storage = lazy EscrowStorage.load();
    val parties = storage.parties.load();
    val authorities = storage.authorities.load();

    return {
        state: storage.state,
        failedTransfers: storage.failedTransfers,
        emergencyAt: storage.emergencyAt,
        dealId: storage.dealId,
        amount: storage.amount,
        emergencyCap: storage.emergencyCap,
        feeAmount: storage.feeAmount(),
        payoutAmount: storage.payoutAmount(),
        termsHash: storage.termsHash,
        jettonWallet: storage.jettonWallet,
        customer: parties.customer,
        executor: parties.executor,
        feeWallet: parties.feeWallet,
        operatorAddress: authorities.operatorAddress,
        arbiter: authorities.arbiter,
        jettonMinter: authorities.jettonMinter,
    };
}

get fun state(): int {
    val storage = lazy EscrowStorage.load();
    return storage.state;
}

// Emergency deadline (unix time): after it, if the deal is not closed, the money can be returned to the customer without
// the platform
get fun emergency_at(): int {
    val storage = lazy EscrowStorage.load();
    return storage.emergencyAt;
}

// Deal terms fingerprint: anyone can use it to verify that the terms were not swapped
get fun terms_hash(): int {
    val storage = lazy EscrowStorage.load();
    return storage.termsHash;
}
