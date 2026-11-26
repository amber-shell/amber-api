// Escrow contract tests in the emulator. Each test is one scenario from the specification.

import "@acton/emulation/network"
import "@acton/emulation/testing"
import "@acton/testing/expect"
import "@contracts/escrow-types"
import "@contracts/messages"
import "@wrappers/Escrow.gen"
import "@wrappers/escrow-helpers"
import "@wrappers/JettonMinter.gen"
import "@wrappers/JettonWallet.gen"
import "@wrappers/jetton-helpers"

import "escrow-test-utils"

// ---------------------------------------------------------------------------
// Deploy and the jetton wallet address (TEP-89)
// ---------------------------------------------------------------------------

get fun `test deploy: escrow learns its jetton wallet from the minter`() {
    val d = setupDeal();
    val data = d.escrow.getEscrowData();

    expect(data.state).toEqual(STATE_AWAITING_DEPOSIT);
    expect(data.jettonWallet!).toEqual(d.minter.getWalletAddress(d.escrow.address));
    expect(data.amount).toEqual(DEAL_AMOUNT);
    expect(data.feeAmount).toEqual(DEAL_FEE);
    expect(data.payoutAmount).toEqual(DEAL_PAYOUT);
    expect(data.customer).toEqual(d.customer.address);
    expect(data.executor).toEqual(d.executor.address);
    expect(data.feeWallet).toEqual(d.feeWallet.address);
}

get fun `test deploy: terms hash is stored and readable`() {
    val d = setupDeal();
    expect(d.escrow.termsHash()).toEqual(TEST_TERMS_HASH);
    expect(d.escrow.getEscrowData().dealId).toEqual(TEST_DEAL_ID);
}

get fun `test init: only operator can initialize`() {
    val d = setupParticipants();
    val res = d.escrow.sendDeployAndInit(d.outsider.address, DEPLOY_VALUE);
    expect(res).toHaveFailedTx<InitEscrow>({
        from: d.outsider.address,
        to: d.escrow.address,
        exitCode: EscrowError.NotOperator,
    });
}

get fun `test init: fee above 10 percent is rejected`() {
    val d = setupParticipants(DEAL_AMOUNT, DEAL_AMOUNT / MAX_FEE_DIVISOR + 1);
    val res = d.escrow.sendDeployAndInit(d.operatorWallet.address, DEPLOY_VALUE);
    expect(res).toHaveFailedTx<InitEscrow>({
        from: d.operatorWallet.address,
        to: d.escrow.address,
        exitCode: EscrowError.InvalidParams,
    });
}

get fun `test init: repeated init after wallet is known is rejected`() {
    val d = setupDeal();
    val res = d.escrow.sendInitEscrow(d.operatorWallet.address, 0);
    expect(res).toHaveFailedTx<InitEscrow>({
        from: d.operatorWallet.address,
        to: d.escrow.address,
        exitCode: EscrowError.WrongState,
    });
}

get fun `test init: fake minter response is rejected`() {
    val d = setupParticipants();
    // Deploy without InitEscrow: the escrow is in the INITIALIZING state
    val deployRes = d.escrow.deploy(d.operatorWallet.address, { value: DEPLOY_VALUE });
    expect(deployRes).toHaveSuccessfulDeploy({ to: d.escrow.address });

    // A stranger "answers on behalf of the minter" and slips in their own address as the jetton wallet
    val res = d.escrow.sendResponseWalletAddress(d.outsider.address, 0, d.outsider.address, null);
    expect(res).toHaveFailedTx<ResponseWalletAddress>({
        from: d.outsider.address,
        to: d.escrow.address,
        exitCode: EscrowError.NotJettonMinter,
    });
    expect(d.escrow.state()).toEqual(STATE_INITIALIZING);
    expect(d.escrow.getEscrowData().jettonWallet).toBeNull();
}

// ---------------------------------------------------------------------------
// Deposit
// ---------------------------------------------------------------------------

get fun `test deposit: exact amount makes the deal funded`() {
    val d = setupDeal();
    val res = sendDeposit(d, DEAL_AMOUNT);

    expect(res).toHaveSuccessfulTx<TransferNotificationForRecipient>({
        from: escrowWallet(d).address,
        to: d.escrow.address,
    });
    expect(d.escrow.state()).toEqual(STATE_FUNDED);
    expect(escrowWallet(d).getJettonBalance()).toEqual(DEAL_AMOUNT);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED - DEAL_AMOUNT);
}

get fun `test deposit: wrong amount is returned to the sender`() {
    val d = setupDeal();
    sendDeposit(d, 500000000);   // 500 instead of 900

    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);
    expect(escrowWallet(d).getJettonBalance()).toEqual(0);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

get fun `test deposit: second deposit after funded is returned`() {
    val d = setupFundedDeal();
    sendDeposit(d, DEAL_AMOUNT);

    expect(d.escrow.state()).toEqual(STATE_FUNDED);
    expect(escrowWallet(d).getJettonBalance()).toEqual(DEAL_AMOUNT);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED - DEAL_AMOUNT);
}

get fun `test deposit: forged notification from outsider is rejected`() {
    val d = setupDeal();
    val res = d.escrow.sendTransferNotificationForRecipient(
        d.outsider.address,
        0,
        DEAL_AMOUNT,
        d.outsider.address,
        PayloadInline { value: createEmptySlice() },
    );
    expect(res).toHaveFailedTx<TransferNotificationForRecipient>({
        from: d.outsider.address,
        to: d.escrow.address,
        exitCode: EscrowError.NotJettonWallet,
    });
    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);
}

get fun `test deposit: fake token is rejected`() {
    val d = setupDeal();
    // An attacker issues their own token with the same name and sends it to the escrow
    val fakeAdmin = testing.treasury("fake-admin");
    val fakeMinter = deployToken(fakeAdmin, "fake-usdt");
    mintTokens(fakeMinter, fakeAdmin, d.customer.address, DEAL_AMOUNT);
    val fakeWallet = walletOf(fakeMinter, d.customer.address);

    val res = fakeWallet.sendTransfer(
        d.customer.address, grams("0.3"), DEAL_AMOUNT, d.escrow.address,
        d.customer.address, null, DEPOSIT_FORWARD_TON, null,
    );
    expect(res).toHaveFailedTx<TransferNotificationForRecipient>({
        from: walletOf(fakeMinter, d.escrow.address).address,
        to: d.escrow.address,
        exitCode: EscrowError.NotJettonWallet,
    });
    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);
}

get fun `test deposit: silent deposit then operator confirms`() {
    val d = setupDeal();
    sendDeposit(d, DEAL_AMOUNT, 0);   // without a notification (as happens with exchanges)

    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);
    expect(escrowWallet(d).getJettonBalance()).toEqual(DEAL_AMOUNT);

    val res = d.escrow.sendConfirmDeposit(d.operatorWallet.address, 0);
    expect(res).toHaveSuccessfulTx<ConfirmDeposit>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(d.escrow.state()).toEqual(STATE_FUNDED);
}

get fun `test deposit: only operator can confirm, and only while awaiting`() {
    val d = setupDeal();
    val res = d.escrow.sendConfirmDeposit(d.customer.address, 0);
    expect(res).toHaveFailedTx<ConfirmDeposit>({
        from: d.customer.address,
        to: d.escrow.address,
        exitCode: EscrowError.NotOperator,
    });

    sendDeposit(d, DEAL_AMOUNT);
    val res2 = d.escrow.sendConfirmDeposit(d.operatorWallet.address, 0);
    expect(res2).toHaveFailedTx<ConfirmDeposit>({
        from: d.operatorWallet.address,
        to: d.escrow.address,
        exitCode: EscrowError.WrongState,
    });
}

// ---------------------------------------------------------------------------
// Payout and refund
// ---------------------------------------------------------------------------

get fun `test release: executor gets exactly 900 and platform gets 9`() {
    val d = setupFundedDeal();
    val res = d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });

    expect(res).toHaveSuccessfulTx<Release>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(d.escrow.state()).toEqual(STATE_RELEASED);
    expect(balanceOf(d, d.executor.address)).toEqual(DEAL_PAYOUT);
    expect(balanceOf(d, d.feeWallet.address)).toEqual(DEAL_FEE);
    expect(escrowWallet(d).getJettonBalance()).toEqual(0);
    expect(d.escrow.getEscrowData().failedTransfers).toEqual(0);
}

get fun `test release: arbiter can release too`() {
    val d = setupFundedDeal();
    d.escrow.sendRelease(d.arbiter.address, 0, { value: OPERATOR_VALUE });

    expect(d.escrow.state()).toEqual(STATE_RELEASED);
    expect(balanceOf(d, d.executor.address)).toEqual(DEAL_PAYOUT);
}

get fun `test release: customer, executor and outsider cannot release`() {
    val d = setupFundedDeal();
    val customerRes = d.escrow.sendRelease(d.customer.address, 0, { value: OPERATOR_VALUE });
    expect(customerRes).toHaveFailedTx<Release>({
        from: d.customer.address, to: d.escrow.address, exitCode: EscrowError.NotOperatorOrArbiter,
    });
    val executorRes = d.escrow.sendRelease(d.executor.address, 0, { value: OPERATOR_VALUE });
    expect(executorRes).toHaveFailedTx<Release>({
        from: d.executor.address, to: d.escrow.address, exitCode: EscrowError.NotOperatorOrArbiter,
    });
    val outsiderRes = d.escrow.sendRelease(d.outsider.address, 0, { value: OPERATOR_VALUE });
    expect(outsiderRes).toHaveFailedTx<Release>({
        from: d.outsider.address, to: d.escrow.address, exitCode: EscrowError.NotOperatorOrArbiter,
    });
    expect(d.escrow.state()).toEqual(STATE_FUNDED);
    expect(escrowWallet(d).getJettonBalance()).toEqual(DEAL_AMOUNT);
}

get fun `test release: not possible before deposit`() {
    val d = setupDeal();
    val res = d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    expect(res).toHaveFailedTx<Release>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
}

get fun `test release: second release is rejected`() {
    val d = setupFundedDeal();
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    val res = d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    expect(res).toHaveFailedTx<Release>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    expect(balanceOf(d, d.executor.address)).toEqual(DEAL_PAYOUT);
}

get fun `test release: not enough gas is rejected`() {
    val d = setupFundedDeal();
    val res = d.escrow.sendRelease(d.operatorWallet.address, 0, { value: grams("0.05") });
    expect(res).toHaveFailedTx<Release>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.NotEnoughGas,
    });
    expect(d.escrow.state()).toEqual(STATE_FUNDED);
}

get fun `test release: zero fee sends the whole amount to executor`() {
    val d = setupDeal(DEAL_AMOUNT, 0);
    sendDeposit(d, DEAL_AMOUNT);
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });

    expect(balanceOf(d, d.executor.address)).toEqual(DEAL_AMOUNT);
    expect(balanceOf(d, d.feeWallet.address)).toEqual(0);
}

get fun `test refund: customer gets the full amount back`() {
    val d = setupFundedDeal();
    val res = d.escrow.sendRefund(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });

    expect(res).toHaveSuccessfulTx<Refund>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(d.escrow.state()).toEqual(STATE_REFUNDED);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
    expect(balanceOf(d, d.executor.address)).toEqual(0);
    expect(balanceOf(d, d.feeWallet.address)).toEqual(0);
}

get fun `test refund: arbiter can refund, outsider cannot`() {
    val d = setupFundedDeal();
    val outsiderRes = d.escrow.sendRefund(d.outsider.address, 0, { value: OPERATOR_VALUE });
    expect(outsiderRes).toHaveFailedTx<Refund>({
        from: d.outsider.address, to: d.escrow.address, exitCode: EscrowError.NotOperatorOrArbiter,
    });

    d.escrow.sendRefund(d.arbiter.address, 0, { value: OPERATOR_VALUE });
    expect(d.escrow.state()).toEqual(STATE_REFUNDED);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

get fun `test refund: no release after refund`() {
    val d = setupFundedDeal();
    d.escrow.sendRefund(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    val res = d.escrow.sendRelease(d.arbiter.address, 0, { value: OPERATOR_VALUE });
    expect(res).toHaveFailedTx<Release>({
        from: d.arbiter.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    expect(balanceOf(d, d.executor.address)).toEqual(0);
}

// ---------------------------------------------------------------------------
// Stuck money and transfer retries
// ---------------------------------------------------------------------------

get fun `test return to customer: silent wrong deposit goes back to customer`() {
    val d = setupDeal();
    sendDeposit(d, 500000000, 0);   // "silently" and the wrong amount
    expect(escrowWallet(d).getJettonBalance()).toEqual(500000000);

    val res = d.escrow.sendReturnToCustomer(d.operatorWallet.address, 0, 500000000, { value: OPERATOR_VALUE });
    expect(res).toHaveSuccessfulTx<ReturnToCustomer>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(escrowWallet(d).getJettonBalance()).toEqual(0);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);
}

get fun `test return to customer: forbidden in funded deal and for non-operator`() {
    val d = setupFundedDeal();
    val res = d.escrow.sendReturnToCustomer(d.operatorWallet.address, 0, DEAL_AMOUNT, { value: OPERATOR_VALUE });
    expect(res).toHaveFailedTx<ReturnToCustomer>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    val res2 = d.escrow.sendReturnToCustomer(d.arbiter.address, 0, DEAL_AMOUNT, { value: OPERATOR_VALUE });
    expect(res2).toHaveFailedTx<ReturnToCustomer>({
        from: d.arbiter.address, to: d.escrow.address, exitCode: EscrowError.NotOperator,
    });
    expect(escrowWallet(d).getJettonBalance()).toEqual(DEAL_AMOUNT);
}

get fun `test operator lie: confirming a missing deposit cannot create money`() {
    val d = setupDeal();
    // A compromised operator "confirms" a deposit that does not exist and tries to pay out
    d.escrow.sendConfirmDeposit(d.operatorWallet.address, 0);
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });

    expect(balanceOf(d, d.executor.address)).toEqual(0);
    expect(balanceOf(d, d.feeWallet.address)).toEqual(0);
    // Both transfers bounced with an error, the escrow remembered it
    expect(d.escrow.getEscrowData().failedTransfers).toEqual(FAILED_PAYOUT | FAILED_FEE);
}

get fun `test retry: failed transfers can be repeated once money is there`() {
    val d = setupDeal();
    d.escrow.sendConfirmDeposit(d.operatorWallet.address, 0);
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    expect(d.escrow.getEscrowData().failedTransfers).toEqual(FAILED_PAYOUT | FAILED_FEE);

    // The money arrived later and "silently"
    sendDeposit(d, DEAL_AMOUNT, 0);

    d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, QUERY_PAYOUT, { value: OPERATOR_VALUE });
    d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, QUERY_FEE, { value: OPERATOR_VALUE });

    expect(balanceOf(d, d.executor.address)).toEqual(DEAL_PAYOUT);
    expect(balanceOf(d, d.feeWallet.address)).toEqual(DEAL_FEE);
    expect(d.escrow.getEscrowData().failedTransfers).toEqual(0);
}

get fun `test retry: cannot pay twice`() {
    val d = setupFundedDeal();
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    // Retrying an already successful payout: the escrow wallet is empty, it will not pay a second time
    d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, QUERY_PAYOUT, { value: OPERATOR_VALUE });

    expect(balanceOf(d, d.executor.address)).toEqual(DEAL_PAYOUT);
    expect(d.escrow.getEscrowData().failedTransfers).toEqual(FAILED_PAYOUT);
}

get fun `test retry: wrong kind or wrong state is rejected`() {
    val d = setupFundedDeal();
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });

    val refundRetry = d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, QUERY_REFUND, { value: OPERATOR_VALUE });
    expect(refundRetry).toHaveFailedTx<RetryTransfer>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    val badKind = d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, 99, { value: OPERATOR_VALUE });
    expect(badKind).toHaveFailedTx<RetryTransfer>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.InvalidParams,
    });
    val outsider = d.escrow.sendRetryTransfer(d.outsider.address, 0, QUERY_PAYOUT, { value: OPERATOR_VALUE });
    expect(outsider).toHaveFailedTx<RetryTransfer>({
        from: d.outsider.address, to: d.escrow.address, exitCode: EscrowError.NotOperator,
    });
}

// ---------------------------------------------------------------------------
// Other
// ---------------------------------------------------------------------------

get fun `test messages: unknown message fails, empty top-up is accepted`() {
    val d = setupDeal();
    val res = d.escrow.sendAny(d.outsider.address, beginCell().storeUint(0x999, 32).endCell());
    expect(res).toHaveFailedTx({
        from: d.outsider.address, to: d.escrow.address, exitCode: EscrowError.InvalidMessage,
    });
    val res2 = d.escrow.sendAny(d.outsider.address, createEmptyCell());
    expect(res2).toHaveSuccessfulTx({ from: d.outsider.address, to: d.escrow.address });
}

get fun `test retry: failed refund can be repeated`() {
    val d = setupDeal();
    d.escrow.sendConfirmDeposit(d.operatorWallet.address, 0);
    d.escrow.sendRefund(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    expect(d.escrow.getEscrowData().failedTransfers).toEqual(FAILED_REFUND);

    sendDeposit(d, DEAL_AMOUNT, 0);
    d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, QUERY_REFUND, { value: OPERATOR_VALUE });

    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
    expect(d.escrow.getEscrowData().failedTransfers).toEqual(0);
}

get fun `test deposit: tokens minted straight to escrow go to customer`() {
    val d = setupDeal();
    // Such a transfer has no sender (transferInitiator = null) -> refund to the customer
    d.minter.sendMint(d.admin.address, d.escrow.address, 100000000, DEPOSIT_FORWARD_TON, grams("0.3"));

    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);
    expect(escrowWallet(d).getJettonBalance()).toEqual(0);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED + 100000000);
}

get fun `test deposit: wrong deposit with too little gas stays and can be returned`() {
    val d = setupDeal();
    // The notification arrived but carries little gas: the escrow does not spend ITS OWN GRAM on the return
    sendDeposit(d, 500000000, 1000000);   // 0.001 GRAM for the notification

    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);
    expect(escrowWallet(d).getJettonBalance()).toEqual(500000000);

    d.escrow.sendReturnToCustomer(d.operatorWallet.address, 0, 500000000, { value: OPERATOR_VALUE });
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

// ---------------------------------------------------------------------------
// Tests from mutation testing: each covers a contract line
// whose breakage the previous tests did not notice.
// ---------------------------------------------------------------------------

// Important: without the state check a retry could pay out money from a deal that is not closed yet
get fun `test retry: payout and fee retry are impossible while the deal is funded`() {
    val d = setupFundedDeal();
    val payoutRetry = d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, QUERY_PAYOUT, { value: OPERATOR_VALUE });
    expect(payoutRetry).toHaveFailedTx<RetryTransfer>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    val feeRetry = d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, QUERY_FEE, { value: OPERATOR_VALUE });
    expect(feeRetry).toHaveFailedTx<RetryTransfer>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    expect(balanceOf(d, d.executor.address)).toEqual(0);
    expect(balanceOf(d, d.feeWallet.address)).toEqual(0);
    expect(escrowWallet(d).getJettonBalance()).toEqual(DEAL_AMOUNT);
}

get fun `test refund: impossible before deposit and after release`() {
    val d = setupDeal();
    val early = d.escrow.sendRefund(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    expect(early).toHaveFailedTx<Refund>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });

    sendDeposit(d, DEAL_AMOUNT);
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    val late = d.escrow.sendRefund(d.arbiter.address, 0, { value: OPERATOR_VALUE });
    expect(late).toHaveFailedTx<Refund>({
        from: d.arbiter.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED - DEAL_AMOUNT);
}

get fun `test retry: fee retry with zero fee is rejected`() {
    val d = setupDeal(DEAL_AMOUNT, 0);
    sendDeposit(d, DEAL_AMOUNT);
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    val res = d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, QUERY_FEE, { value: OPERATOR_VALUE });
    expect(res).toHaveFailedTx<RetryTransfer>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.InvalidParams,
    });
}

get fun `test release: zero fee sends no transfer to the fee wallet at all`() {
    val d = setupDeal(DEAL_AMOUNT, 0);
    sendDeposit(d, DEAL_AMOUNT);
    val res = d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    expect(res).toNotHaveTx<InternalTransferStep>({
        to: walletOf(d.minter, d.feeWallet.address).address,
    });
}

// A stub minter (a regular wallet) to send minter answers to the escrow by hand
get fun `test init: minter response is accepted once and must contain an address`() {
    val d = setupParticipants();
    val stub = testing.treasury("minter-stub");
    val escrow = buildEscrow(d, DEAL_AMOUNT, FEE, stub.address);
    escrow.sendDeployAndInit(d.operatorWallet.address, DEPLOY_VALUE);
    expect(escrow.state()).toEqual(STATE_INITIALIZING);

    val empty = escrow.sendResponseWalletAddress(stub.address, 0, null, null);
    expect(empty).toHaveFailedTx<ResponseWalletAddress>({
        from: stub.address, to: escrow.address, exitCode: EscrowError.InvalidParams,
    });

    val firstWallet = testing.treasury("wallet-1").address;
    escrow.sendResponseWalletAddress(stub.address, 0, firstWallet, null);
    expect(escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);

    val second = escrow.sendResponseWalletAddress(stub.address, 0, testing.treasury("wallet-2").address, null);
    expect(second).toHaveFailedTx<ResponseWalletAddress>({
        from: stub.address, to: escrow.address, exitCode: EscrowError.WrongState,
    });
    expect(escrow.getEscrowData().jettonWallet!).toEqual(firstWallet);
}

get fun `test init: zero deal amount is rejected`() {
    val zero = setupParticipants(0, 0);
    val res = zero.escrow.sendDeployAndInit(zero.operatorWallet.address, DEPLOY_VALUE);
    expect(res).toHaveFailedTx<InitEscrow>({
        from: zero.operatorWallet.address, to: zero.escrow.address, exitCode: EscrowError.InvalidParams,
    });
}

get fun `test init: exactly 10 percent fee is allowed`() {
    val maxFee = setupDeal(DEAL_AMOUNT, DEAL_AMOUNT / MAX_FEE_DIVISOR);
    expect(maxFee.escrow.getEscrowData().feeAmount).toEqual(90900000);
}

get fun `test return to customer: amount of zero jettons is rejected`() {
    val d = setupDeal();
    val res = d.escrow.sendReturnToCustomer(d.operatorWallet.address, 0, 0, { value: OPERATOR_VALUE });
    expect(res).toHaveFailedTx<ReturnToCustomer>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.InvalidParams,
    });
}

get fun `test return to customer: more than balance fails without marking deal transfers`() {
    val d = setupDeal();
    sendDeposit(d, 500000000, 0);
    d.escrow.sendReturnToCustomer(d.operatorWallet.address, 0, 600000000, { value: OPERATOR_VALUE });

    expect(escrowWallet(d).getJettonBalance()).toEqual(500000000);
    expect(d.escrow.getEscrowData().failedTransfers).toEqual(0);
}

// Gas: exactly the minimum passes, slightly less does not
get fun `test gas: release needs two transfers plus reserve`() {
    val d = setupFundedDeal();
    val low = d.escrow.sendRelease(d.operatorWallet.address, 0, { value: 2 * TRANSFER_VALUE });
    expect(low).toHaveFailedTx<Release>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.NotEnoughGas,
    });
    val exact = d.escrow.sendRelease(d.operatorWallet.address, 0, { value: 2 * TRANSFER_VALUE + GAS_RESERVE });
    expect(exact).toHaveSuccessfulTx<Release>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(balanceOf(d, d.executor.address)).toEqual(DEAL_PAYOUT);
}

get fun `test gas: refund needs one transfer plus reserve`() {
    val d = setupFundedDeal();
    val low = d.escrow.sendRefund(d.operatorWallet.address, 0, { value: TRANSFER_VALUE });
    expect(low).toHaveFailedTx<Refund>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.NotEnoughGas,
    });
    val exact = d.escrow.sendRefund(d.operatorWallet.address, 0, { value: TRANSFER_VALUE + GAS_RESERVE });
    expect(exact).toHaveSuccessfulTx<Refund>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

get fun `test gas: return to customer needs one transfer plus reserve`() {
    val d = setupDeal();
    sendDeposit(d, 500000000, 0);
    val low = d.escrow.sendReturnToCustomer(d.operatorWallet.address, 0, 500000000, { value: TRANSFER_VALUE });
    expect(low).toHaveFailedTx<ReturnToCustomer>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.NotEnoughGas,
    });
    val exact = d.escrow.sendReturnToCustomer(d.operatorWallet.address, 0, 500000000, { value: TRANSFER_VALUE + GAS_RESERVE });
    expect(exact).toHaveSuccessfulTx<ReturnToCustomer>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

get fun `test gas: retry needs one transfer plus reserve`() {
    val d = setupDeal();
    d.escrow.sendConfirmDeposit(d.operatorWallet.address, 0);
    d.escrow.sendRefund(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    sendDeposit(d, DEAL_AMOUNT, 0);

    val low = d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, QUERY_REFUND, { value: TRANSFER_VALUE });
    expect(low).toHaveFailedTx<RetryTransfer>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.NotEnoughGas,
    });
    val exact = d.escrow.sendRetryTransfer(d.operatorWallet.address, 0, QUERY_REFUND, { value: TRANSFER_VALUE + GAS_RESERVE });
    expect(exact).toHaveSuccessfulTx<RetryTransfer>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

// ---------------------------------------------------------------------------
// Emergency exit: the platform is gone, the money must return to the customer (gas from the emergency reserve)
// ---------------------------------------------------------------------------

get fun `test emergency: before the deadline it is not accepted`() {
    val d = setupFundedDeal();
    advanceTime(EMERGENCY_DELAY - DAY);   // one more day until the deadline

    val res = sendEmergency(d);
    expect(res.isAccepted()).toBeFalse();
    expect(d.escrow.state()).toEqual(STATE_FUNDED);
    expect(escrowWallet(d).getJettonBalance()).toEqual(DEAL_AMOUNT);
}

get fun `test emergency: after the deadline the customer gets everything back`() {
    val d = setupFundedDeal();
    advanceTime(EMERGENCY_DELAY);

    // External message: the sender has neither a wallet nor GRAM - gas is paid from the contract's emergency reserve
    val res = sendEmergency(d);
    expect(res.isAccepted()).toBeTrue();
    expect(d.escrow.state()).toEqual(STATE_REFUNDED);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
    expect(balanceOf(d, d.executor.address)).toEqual(0);
    expect(balanceOf(d, d.feeWallet.address)).toEqual(0);
}

get fun `test emergency: a repeated emergency message is not accepted`() {
    val d = setupFundedDeal();
    advanceTime(EMERGENCY_DELAY);
    sendEmergency(d);

    val again = sendEmergency(d);
    expect(again.isAccepted()).toBeFalse();
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

get fun `test emergency: works for a silent deposit the contract never saw`() {
    val d = setupDeal();
    sendDeposit(d, DEAL_AMOUNT, 0);   // the money arrived "silently", and the platform never confirmed it
    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);
    advanceTime(EMERGENCY_DELAY);

    expect(sendEmergency(d).isAccepted()).toBeTrue();
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
    expect(d.escrow.state()).toEqual(STATE_REFUNDED);
}

get fun `test emergency: unpaid deal is closed, a late deposit comes back automatically`() {
    val d = setupDeal();
    advanceTime(EMERGENCY_DELAY);
    expect(sendEmergency(d).isAccepted()).toBeTrue();
    expect(d.escrow.state()).toEqual(STATE_REFUNDED);

    sendDeposit(d, DEAL_AMOUNT);   // the customer mistakenly pays into a closed deal
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
    expect(escrowWallet(d).getJettonBalance()).toEqual(0);
}

get fun `test emergency: a closed deal cannot be touched`() {
    val d = setupFundedDeal();
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    advanceTime(EMERGENCY_DELAY);

    expect(sendEmergency(d).isAccepted()).toBeFalse();
    expect(balanceOf(d, d.executor.address)).toEqual(DEAL_PAYOUT);
    expect(d.escrow.state()).toEqual(STATE_RELEASED);
}

get fun `test emergency: operator can move the deadline forward`() {
    val d = setupFundedDeal();
    val newDeadline = d.escrow.getEscrowData().emergencyAt + 30 * DAY;   // e.g. the work deadline was extended
    val res = d.escrow.sendExtendEmergency(d.operatorWallet.address, 0, newDeadline);
    expect(res).toHaveSuccessfulTx<ExtendEmergency>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(d.escrow.emergencyAt()).toEqual(newDeadline);

    advanceTime(EMERGENCY_DELAY);
    expect(sendEmergency(d).isAccepted()).toBeFalse();   // the old deadline passed, but it was moved
    advanceTime(30 * DAY);
    expect(sendEmergency(d).isAccepted()).toBeTrue();
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

get fun `test emergency: arbiter can extend too, nobody can shorten`() {
    val d = setupFundedDeal();
    val current = d.escrow.getEscrowData().emergencyAt;

    val back = d.escrow.sendExtendEmergency(d.operatorWallet.address, 0, current - DAY);
    expect(back).toHaveFailedTx<ExtendEmergency>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.InvalidParams,
    });
    val same = d.escrow.sendExtendEmergency(d.arbiter.address, 0, current);
    expect(same).toHaveFailedTx<ExtendEmergency>({
        from: d.arbiter.address, to: d.escrow.address, exitCode: EscrowError.InvalidParams,
    });
    val byCustomer = d.escrow.sendExtendEmergency(d.customer.address, 0, current + DAY);
    expect(byCustomer).toHaveFailedTx<ExtendEmergency>({
        from: d.customer.address, to: d.escrow.address, exitCode: EscrowError.NotOperatorOrArbiter,
    });

    d.escrow.sendExtendEmergency(d.arbiter.address, 0, current + DAY);
    expect(d.escrow.emergencyAt()).toEqual(current + DAY);
}

get fun `test emergency: deadline cannot be moved after the deal is closed`() {
    val d = setupFundedDeal();
    d.escrow.sendRefund(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    val res = d.escrow.sendExtendEmergency(d.operatorWallet.address, 0, d.escrow.emergencyAt() + DAY);
    expect(res).toHaveFailedTx<ExtendEmergency>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
}

get fun `test init: emergency deadline in the past is rejected`() {
    val d = setupParticipants();
    advanceTime(EMERGENCY_DELAY);   // by the time of the deploy the emergency deadline has come (exactly "now" is not allowed either)
    val res = d.escrow.sendDeployAndInit(d.operatorWallet.address, DEPLOY_VALUE);
    expect(res).toHaveFailedTx<InitEscrow>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.InvalidParams,
    });
}

get fun `test init: deploy without a charged battery is rejected`() {
    val d = setupParticipants();
    // Slightly less than needed (GAS_RESERVE short): after the minter request there would be no reserve for the emergency refund
    val res = d.escrow.sendDeployAndInit(d.operatorWallet.address, WALLET_DISCOVERY_VALUE + EMERGENCY_RESERVE);
    expect(res).toHaveFailedTx<InitEscrow>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.NotEnoughGas,
    });
}

get fun `test init: deploy with exactly the minimum battery works`() {
    val d = setupParticipants();
    val res = d.escrow.sendDeployAndInit(d.operatorWallet.address, WALLET_DISCOVERY_VALUE + EMERGENCY_RESERVE + GAS_RESERVE);
    expect(res).toHaveSuccessfulDeploy({ to: d.escrow.address });
    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);
}

get fun `test emergency: an external message of another kind is not accepted`() {
    val d = setupFundedDeal();
    advanceTime(EMERGENCY_DELAY);

    // The deadline passed, but the external message is not EmergencyRefund - the contract must not accept it or pay for it
    val wrong = net.sendExternal(net.createExternalMessage(d.escrow.address, Release { queryId: 0 }));
    expect(wrong.isAccepted()).toBeFalse();
    expect(d.escrow.state()).toEqual(STATE_FUNDED);
}

get fun `test emergency: not accepted when the battery is empty`() {
    val d = setupParticipants();
    // Artificial: the contract is immediately FUNDED but has almost no GRAM (the emergency reserve is not charged).
    // In reality this does not happen (InitEscrow checks the reserve) - the test checks the guard in the exit itself.
    val drained = Escrow.fromStorage({
        state: STATE_FUNDED,
        failedTransfers: 0,
        dealId: TEST_DEAL_ID,
        emergencyAt: testing.getNow() + EMERGENCY_DELAY,
        emergencyCap: 0,
        amount: DEAL_AMOUNT,
        fee: FEE,
        termsHash: TEST_TERMS_HASH,
        jettonWallet: d.minter.getWalletAddress(d.customer.address),
        parties: EscrowParties {
            customer: d.customer.address,
            executor: d.executor.address,
            feeWallet: d.feeWallet.address,
        }.toCell(),
        authorities: EscrowAuthorities {
            operatorAddress: d.operatorWallet.address,
            arbiter: d.arbiter.address,
            jettonMinter: d.minter.address,
        }.toCell(),
    });
    drained.deploy(d.operatorWallet.address, { value: TRANSFER_VALUE });   // 0.1 < 0.12 required
    advanceTime(EMERGENCY_DELAY);

    val res = net.sendExternal(net.createExternalMessage(drained.address, EmergencyRefund {}));
    expect(res.isAccepted()).toBeFalse();
    expect(drained.state()).toEqual(STATE_FUNDED);
}

get fun `test battery: operator takes the leftover back after the deal is closed`() {
    val d = setupFundedDeal();
    val early = d.escrow.sendWithdrawTon(d.operatorWallet.address, 0);
    expect(early).toHaveFailedTx<WithdrawTon>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });

    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    val byOutsider = d.escrow.sendWithdrawTon(d.outsider.address, 0);
    expect(byOutsider).toHaveFailedTx<WithdrawTon>({
        from: d.outsider.address, to: d.escrow.address, exitCode: EscrowError.NotOperator,
    });

    val res = d.escrow.sendWithdrawTon(d.operatorWallet.address, 0);
    expect(res).toHaveSuccessfulTx({ from: d.escrow.address, to: d.operatorWallet.address });
    // USDT untouched: the payout to the executor is still there
    expect(balanceOf(d, d.executor.address)).toEqual(DEAL_PAYOUT);
}

// ---------------------------------------------------------------------------
// v2: cancelling an unpaid deal (Cancel) and a late deposit into a cancelled deal.
// Goal: nobody loses money, even if the platform broke at an unlucky moment or disappeared.
// ---------------------------------------------------------------------------

// Deploy without InitEscrow: the escrow is "stuck" in INITIALIZING (as if the minter has not answered yet)
fun deployWithoutMinterAnswer(d: DealSetup) {
    val res = d.escrow.deploy(d.operatorWallet.address, { value: DEPLOY_VALUE });
    expect(res).toHaveSuccessfulDeploy({ to: d.escrow.address });
    expect(d.escrow.state()).toEqual(STATE_INITIALIZING);
}

get fun `test cancel: operator cancels an unpaid deal`() {
    val d = setupDeal();
    val res = d.escrow.sendCancel(d.operatorWallet.address, 0);
    expect(res).toHaveSuccessfulTx<Cancel>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(d.escrow.state()).toEqual(STATE_CANCELLED);
}

get fun `test cancel: arbiter can cancel, customer and outsider cannot`() {
    val d = setupDeal();
    val byCustomer = d.escrow.sendCancel(d.customer.address, 0);
    expect(byCustomer).toHaveFailedTx<Cancel>({
        from: d.customer.address, to: d.escrow.address, exitCode: EscrowError.NotOperatorOrArbiter,
    });
    val byOutsider = d.escrow.sendCancel(d.outsider.address, 0);
    expect(byOutsider).toHaveFailedTx<Cancel>({
        from: d.outsider.address, to: d.escrow.address, exitCode: EscrowError.NotOperatorOrArbiter,
    });
    expect(d.escrow.state()).toEqual(STATE_AWAITING_DEPOSIT);

    val byArbiter = d.escrow.sendCancel(d.arbiter.address, 0);
    expect(byArbiter).toHaveSuccessfulTx<Cancel>({ from: d.arbiter.address, to: d.escrow.address });
    expect(d.escrow.state()).toEqual(STATE_CANCELLED);
}

// "Deposit vs cancel" race: the deposit came first -> the cancel is rejected, the money stays (then Refund)
get fun `test cancel: a funded deal cannot be cancelled`() {
    val d = setupFundedDeal();
    val res = d.escrow.sendCancel(d.operatorWallet.address, 0);
    expect(res).toHaveFailedTx<Cancel>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    expect(d.escrow.state()).toEqual(STATE_FUNDED);
    expect(escrowWallet(d).getJettonBalance()).toEqual(DEAL_AMOUNT);
}

get fun `test cancel: a cancelled deal cannot be cancelled twice`() {
    val d = setupDeal();
    d.escrow.sendCancel(d.operatorWallet.address, 0);
    val again = d.escrow.sendCancel(d.operatorWallet.address, 0);
    expect(again).toHaveFailedTx<Cancel>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
}

// The main scenario: cancel, then the deposit "in flight" still arrived -> returned by itself, without the platform
get fun `test cancel: a late deposit comes back by itself`() {
    val d = setupDeal();
    d.escrow.sendCancel(d.operatorWallet.address, 0);

    sendDeposit(d, DEAL_AMOUNT);
    expect(d.escrow.state()).toEqual(STATE_CANCELLED);
    expect(escrowWallet(d).getJettonBalance()).toEqual(0);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

get fun `test cancel: a silent late deposit is returned by the operator`() {
    val d = setupDeal();
    d.escrow.sendCancel(d.operatorWallet.address, 0);
    sendDeposit(d, DEAL_AMOUNT, 0);   // without a notification: the escrow did not learn about the money
    expect(escrowWallet(d).getJettonBalance()).toEqual(DEAL_AMOUNT);

    val res = d.escrow.sendReturnToCustomer(d.operatorWallet.address, 0, DEAL_AMOUNT, { value: OPERATOR_VALUE });
    expect(res).toHaveSuccessfulTx<ReturnToCustomer>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
    expect(d.escrow.state()).toEqual(STATE_CANCELLED);
}

get fun `test cancel: no release, refund, confirm or extend in a cancelled deal`() {
    val d = setupDeal();
    d.escrow.sendCancel(d.operatorWallet.address, 0);
    sendDeposit(d, DEAL_AMOUNT, 0);   // even if the money lies "silently" in the wallet

    val release = d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    expect(release).toHaveFailedTx<Release>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    val refund = d.escrow.sendRefund(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    expect(refund).toHaveFailedTx<Refund>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    val confirm = d.escrow.sendConfirmDeposit(d.operatorWallet.address, 0);
    expect(confirm).toHaveFailedTx<ConfirmDeposit>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    val extend = d.escrow.sendExtendEmergency(d.operatorWallet.address, 0, d.escrow.emergencyAt() + DAY);
    expect(extend).toHaveFailedTx<ExtendEmergency>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    expect(balanceOf(d, d.executor.address)).toEqual(0);
    expect(d.escrow.state()).toEqual(STATE_CANCELLED);
}

// Cancelled before the minter answered: the answer is still accepted (the wallet address), the escrow stays cancelled
get fun `test cancel: works before the minter answers, late answer still saves the wallet`() {
    val d = setupParticipants();
    deployWithoutMinterAnswer(d);

    val cancel = d.escrow.sendCancel(d.operatorWallet.address, 0);
    expect(cancel).toHaveSuccessfulTx<Cancel>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(d.escrow.state()).toEqual(STATE_CANCELLED);

    val wallet = d.minter.getWalletAddress(d.escrow.address);
    val answer = d.escrow.sendResponseWalletAddress(d.minter.address, 0, wallet, null);
    expect(answer).toHaveSuccessfulTx<ResponseWalletAddress>({ from: d.minter.address, to: d.escrow.address });
    expect(d.escrow.state()).toEqual(STATE_CANCELLED);
    expect(d.escrow.getEscrowData().jettonWallet!).toEqual(wallet);

    // A second "answer" will not overwrite the address
    val again = d.escrow.sendResponseWalletAddress(d.minter.address, 0, d.outsider.address, null);
    expect(again).toHaveFailedTx<ResponseWalletAddress>({
        from: d.minter.address, to: d.escrow.address, exitCode: EscrowError.WrongState,
    });
    expect(d.escrow.getEscrowData().jettonWallet!).toEqual(wallet);

    // And a late deposit with a notification now returns by itself
    sendDeposit(d, DEAL_AMOUNT);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

// No platform: a "silent" late deposit into a cancelled deal is returned by the emergency exit
get fun `test cancel: emergency returns a silent late deposit when the platform is gone`() {
    val d = setupDeal();
    d.escrow.sendCancel(d.operatorWallet.address, 0);
    sendDeposit(d, DEAL_AMOUNT, 0);

    advanceTime(EMERGENCY_DELAY - DAY);
    expect(sendEmergency(d).isAccepted()).toBeFalse();   // too early
    expect(escrowWallet(d).getJettonBalance()).toEqual(DEAL_AMOUNT);

    advanceTime(DAY);
    expect(sendEmergency(d).isAccepted()).toBeTrue();
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
    expect(d.escrow.state()).toEqual(STATE_REFUNDED);
}

// An escrow without a wallet address: the emergency message is rejected BEFORE paying for gas - the reserve cannot be drained
get fun `test cancel: emergency without a known jetton wallet is not accepted`() {
    val d = setupParticipants();
    deployWithoutMinterAnswer(d);
    d.escrow.sendCancel(d.operatorWallet.address, 0);
    advanceTime(EMERGENCY_DELAY);

    val before = testing.getAccountBalance(d.escrow.address);
    expect(sendEmergency(d).isAccepted()).toBeFalse();
    expect(sendEmergency(d).isAccepted()).toBeFalse();
    expect(testing.getAccountBalance(d.escrow.address)).toEqual(before);
    expect(d.escrow.state()).toEqual(STATE_CANCELLED);
}

// An empty cancelled deal: the emergency message just closes it (a transfer from an empty wallet fails),
// and a late deposit after that still returns by itself
get fun `test cancel: emergency on an empty cancelled deal just closes it`() {
    val d = setupDeal();
    d.escrow.sendCancel(d.operatorWallet.address, 0);
    advanceTime(EMERGENCY_DELAY);

    expect(sendEmergency(d).isAccepted()).toBeTrue();
    expect(d.escrow.state()).toEqual(STATE_REFUNDED);
    expect(sendEmergency(d).isAccepted()).toBeFalse();   // a repeat does not spend the reserve

    sendDeposit(d, DEAL_AMOUNT);
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

// Emergency reserve, option A: from a cancelled escrow the operator withdraws everything except the reserve for one emergency refund
get fun `test cancel: battery withdrawal keeps one emergency charge`() {
    val d = setupDeal();
    d.escrow.sendCancel(d.operatorWallet.address, 0);

    val res = d.escrow.sendWithdrawTon(d.operatorWallet.address, 0);
    expect(res).toHaveSuccessfulTx({ from: d.escrow.address, to: d.operatorWallet.address });
    expect(testing.getAccountBalance(d.escrow.address)).toEqual(EMERGENCY_RESERVE);
}

// The reserve "melts" because of storage fees. Check that it is enough even a year after the emergency deadline.
get fun `test cancel: the kept charge survives a year of storage rent`() {
    val d = setupDeal();
    d.escrow.sendCancel(d.operatorWallet.address, 0);
    d.escrow.sendWithdrawTon(d.operatorWallet.address, 0);

    advanceTime(EMERGENCY_DELAY + 365 * DAY);
    sendDeposit(d, DEAL_AMOUNT, 0);   // a year and a half later someone "silently" sent money, there is no platform

    expect(sendEmergency(d).isAccepted()).toBeTrue();
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

// ---------------------------------------------------------------------------
// v3: exact fee (the executor receives exactly the agreed amount, the customer pays amount + fee)
// ---------------------------------------------------------------------------

// Executor amount 37 USDT, fee 1 % = 0.37, deposit 37.37: no rounding at all
get fun `test v3 fee: executor gets exactly 37 from a 37.37 deposit`() {
    val d = setupDeal(37370000, 370000);
    sendDeposit(d, 37370000);
    expect(d.escrow.state()).toEqual(STATE_FUNDED);
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });

    expect(balanceOf(d, d.executor.address)).toEqual(37000000);
    expect(balanceOf(d, d.feeWallet.address)).toEqual(370000);
    expect(escrowWallet(d).getJettonBalance()).toEqual(0);
    val data = d.escrow.getEscrowData();
    expect(data.feeAmount).toEqual(370000);
    expect(data.payoutAmount).toEqual(37000000);
}

// Refund to the customer - the whole deposit including the fee ("fee only for successful deals")
get fun `test v3 fee: refund returns the deposit including the fee`() {
    val d = setupFundedDeal();
    d.escrow.sendRefund(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
    expect(balanceOf(d, d.feeWallet.address)).toEqual(0);
}

// The fee is larger than the deposit (a backend bug) - the deploy is rejected, not a "negative payout"
get fun `test v3 fee: fee larger than the deposit is rejected`() {
    val d = setupParticipants(1000000, 2000000);
    val res = d.escrow.sendDeployAndInit(d.operatorWallet.address, DEPLOY_VALUE);
    expect(res).toHaveFailedTx<InitEscrow>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.InvalidParams,
    });
}

// ---------------------------------------------------------------------------
// v3 / SEC-14: emergency deadline cap
// ---------------------------------------------------------------------------

get fun `test v3 cap: init sets the cap one year after the initial deadline`() {
    val d = setupDeal();
    val data = d.escrow.getEscrowData();
    expect(data.emergencyCap).toEqual(data.emergencyAt + MAX_EMERGENCY_EXTENSION);
}

// A stolen operator (or arbiter) key cannot push the emergency exit beyond the cap
get fun `test v3 cap: nobody can extend beyond the cap`() {
    val d = setupFundedDeal();
    val cap = d.escrow.getEscrowData().emergencyCap;

    val over = d.escrow.sendExtendEmergency(d.operatorWallet.address, 0, cap + 1);
    expect(over).toHaveFailedTx<ExtendEmergency>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.InvalidParams,
    });
    val overByArbiter = d.escrow.sendExtendEmergency(d.arbiter.address, 0, cap + DAY);
    expect(overByArbiter).toHaveFailedTx<ExtendEmergency>({
        from: d.arbiter.address, to: d.escrow.address, exitCode: EscrowError.InvalidParams,
    });

    val exact = d.escrow.sendExtendEmergency(d.operatorWallet.address, 0, cap);
    expect(exact).toHaveSuccessfulTx<ExtendEmergency>({ from: d.operatorWallet.address, to: d.escrow.address });
    expect(d.escrow.emergencyAt()).toEqual(cap);
}

// Worst case with a stolen key: the deadline was pushed to the cap - after it the money still returns
get fun `test v3 cap: after the cap the customer still gets the money back`() {
    val d = setupFundedDeal();
    val cap = d.escrow.getEscrowData().emergencyCap;
    d.escrow.sendExtendEmergency(d.operatorWallet.address, 0, cap);

    advanceTime(cap - testing.getNow() - DAY);
    expect(sendEmergency(d).isAccepted()).toBeFalse();
    advanceTime(DAY);
    expect(sendEmergency(d).isAccepted()).toBeTrue();
    expect(balanceOf(d, d.customer.address)).toEqual(CUSTOMER_MINTED);
}

// Before InitEscrow there is no cap (0) - the deadline cannot be moved
get fun `test v3 cap: no extension before init`() {
    val d = setupParticipants();
    d.escrow.deploy(d.operatorWallet.address, { value: DEPLOY_VALUE });
    expect(d.escrow.getEscrowData().emergencyCap).toEqual(0);
    val res = d.escrow.sendExtendEmergency(d.operatorWallet.address, 0, d.escrow.emergencyAt() + DAY);
    expect(res).toHaveFailedTx<ExtendEmergency>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.InvalidParams,
    });
}

// A repeated InitEscrow (the minter did not answer) does not raise the cap, even if the deadline was already moved
get fun `test v3 cap: repeated init does not raise the cap`() {
    val d = setupParticipants();
    val stub = testing.treasury("minter-stub");
    val escrow = buildEscrow(d, DEAL_AMOUNT, FEE, stub.address);
    escrow.sendDeployAndInit(d.operatorWallet.address, DEPLOY_VALUE);
    expect(escrow.state()).toEqual(STATE_INITIALIZING);
    val cap = escrow.getEscrowData().emergencyCap;

    escrow.sendExtendEmergency(d.operatorWallet.address, 0, escrow.emergencyAt() + 30 * DAY);
    escrow.sendInitEscrow(d.operatorWallet.address, 0, { value: DEPLOY_VALUE });
    expect(escrow.getEscrowData().emergencyCap).toEqual(cap);
}

// ---------------------------------------------------------------------------
// v3 / SEC-14: the arbiter replaces the operator (the operator key was stolen)
// ---------------------------------------------------------------------------

get fun `test v3 operator: arbiter replaces a compromised operator`() {
    val d = setupFundedDeal();
    val fresh = testing.treasury("new-operator");
    val res = d.escrow.sendSetOperator(d.arbiter.address, 0, fresh.address);
    expect(res).toHaveSuccessfulTx<SetOperator>({ from: d.arbiter.address, to: d.escrow.address });
    expect(d.escrow.getEscrowData().operatorAddress).toEqual(fresh.address);

    // The old (stolen) key can no longer do anything
    val old = d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    expect(old).toHaveFailedTx<Release>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.NotOperatorOrArbiter,
    });
    // The new one can; the money still goes only to the executor and the fee
    d.escrow.sendRelease(fresh.address, 0, { value: OPERATOR_VALUE });
    expect(balanceOf(d, d.executor.address)).toEqual(DEAL_PAYOUT);
    expect(balanceOf(d, d.feeWallet.address)).toEqual(DEAL_FEE);
}

get fun `test v3 operator: only the arbiter can replace the operator`() {
    val d = setupDeal();
    val byOperator = d.escrow.sendSetOperator(d.operatorWallet.address, 0, d.outsider.address);
    expect(byOperator).toHaveFailedTx<SetOperator>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.NotArbiter,
    });
    val byCustomer = d.escrow.sendSetOperator(d.customer.address, 0, d.customer.address);
    expect(byCustomer).toHaveFailedTx<SetOperator>({
        from: d.customer.address, to: d.escrow.address, exitCode: EscrowError.NotArbiter,
    });
    val byOutsider = d.escrow.sendSetOperator(d.outsider.address, 0, d.outsider.address);
    expect(byOutsider).toHaveFailedTx<SetOperator>({
        from: d.outsider.address, to: d.escrow.address, exitCode: EscrowError.NotArbiter,
    });
    expect(d.escrow.getEscrowData().operatorAddress).toEqual(d.operatorWallet.address);
}

// In a closed deal too: the new operator withdraws the remaining reserve
get fun `test v3 operator: new operator takes the battery after the deal is closed`() {
    val d = setupFundedDeal();
    d.escrow.sendRelease(d.operatorWallet.address, 0, { value: OPERATOR_VALUE });
    val fresh = testing.treasury("new-operator");
    d.escrow.sendSetOperator(d.arbiter.address, 0, fresh.address);

    val old = d.escrow.sendWithdrawTon(d.operatorWallet.address, 0);
    expect(old).toHaveFailedTx<WithdrawTon>({
        from: d.operatorWallet.address, to: d.escrow.address, exitCode: EscrowError.NotOperator,
    });
    val res = d.escrow.sendWithdrawTon(fresh.address, 0);
    expect(res).toHaveSuccessfulTx({ from: d.escrow.address, to: fresh.address });
}