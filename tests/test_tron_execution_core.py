from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import replace
from uuid import uuid4

import pytest

from app.blockchain.adapters.tron_mainnet_readonly import (
    TronBlock,
    TronBlockTransaction,
    TronTransactionInfo,
)
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.core.tron_trc20 import TRC20_TRANSFER_TOPIC, TronTransferEvent
from app.services.tron_execution_core import (
    CustomerWithdrawalSource,
    TreasuryPayoutSource,
    TronBroadcastAttempt,
    TronBroadcastResult,
    TronExecutionCore,
    TronExecutionError,
    TronExecutionParameters,
    TronExecutionUncertain,
    TronSignedPayload,
    TronSigningAuthorization,
    TronSigningRequest,
    TronSolidifiedTransfer,
    VerifiedTronSignedTransaction,
    verify_solidified_transfer,
)
from app.services.tron_withdrawal import TronTrc20Call

_TRANSACTION_ID = "a" * 64
_SENDER = "treasury-sender"
_RECIPIENT = "approved-recipient"
_AMOUNT = 20_000_000
_SIGNED_HEX = "abcd"
_SIGNED_HASH = hashlib.sha256(bytes.fromhex(_SIGNED_HEX)).hexdigest()


class _Signer:
    signer_id = "deterministic-test-signer"

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error

    async def sign_transaction(
        self,
        *,
        authorization: TronSigningAuthorization,
        unsigned_transaction: Mapping[str, object],
    ) -> TronSignedPayload:
        del authorization, unsigned_transaction
        if self.error is not None:
            raise self.error
        return TronSignedPayload(self.signer_id, _SIGNED_HEX)


class _Verifier:
    def verify(
        self,
        *,
        signed_transaction_hex: str,
        owner_address: str,
        call: TronTrc20Call,
        maximum_fee_sun: int,
        expected_unsigned_transaction_hash: str | None = None,
        now_ms: int | None = None,
    ) -> VerifiedTronSignedTransaction:
        del maximum_fee_sun, now_ms
        assert signed_transaction_hex == _SIGNED_HEX
        assert owner_address == _SENDER
        assert call.recipient_address == _RECIPIENT
        assert expected_unsigned_transaction_hash == "e" * 64
        return VerifiedTronSignedTransaction(
            transaction_id=_TRANSACTION_ID,
            unsigned_transaction_hash="e" * 64,
            signed_transaction_hash=_SIGNED_HASH,
            signer_address=_SENDER,
            signed_transaction_hex=_SIGNED_HEX,
        )


class _Adapter:
    def __init__(self, source: CustomerWithdrawalSource | TreasuryPayoutSource) -> None:
        self.source = source
        self.call = TronTrc20Call(
            network_key=TRON_MAINNET_NETWORK_KEY,
            contract_address=TRON_MAINNET_USDT_CONTRACT,
            recipient_address=_RECIPIENT,
            amount_base_units=_AMOUNT,
            calldata="",
            intent_fingerprint="f" * 64,
        )
        self.operation = TronExecutionParameters(
            source=source,
            fingerprint="f" * 64,
            network_key=TRON_MAINNET_NETWORK_KEY,
            contract_address=TRON_MAINNET_USDT_CONTRACT,
            sender_address=_SENDER,
            recipient_address=_RECIPIENT,
            amount_base_units=_AMOUNT,
            call=self.call,
            maximum_fee_sun=100,
        )
        self.signing_uncertain = False
        self.persisted = False
        self.broadcast_result: tuple[TronBroadcastResult | None, bool] | None = None

    async def load_operation(
        self,
        source: CustomerWithdrawalSource | TreasuryPayoutSource,
    ) -> TronExecutionParameters:
        assert source == self.source
        return self.operation

    def immutable_fingerprint(self, operation: TronExecutionParameters) -> str:
        return operation.fingerprint

    async def validate_authorization(self, operation: TronExecutionParameters) -> None:
        assert operation.source == self.source

    async def validate_financial_reservation_or_approval(
        self,
        operation: TronExecutionParameters,
    ) -> None:
        assert operation.source == self.source

    async def validate_reconciliation_identity(
        self,
        operation: TronExecutionParameters,
    ) -> None:
        assert operation.source == self.source

    async def record_signing_state(
        self,
        operation: TronExecutionParameters,
        authorization: TronSigningAuthorization,
    ) -> None:
        assert operation.source == self.source
        assert authorization.source == self.source

    async def signed_transaction(
        self,
        operation: TronExecutionParameters,
    ) -> tuple[str, str, str]:
        assert operation.source == self.source
        return _TRANSACTION_ID, _SIGNED_HASH, _SIGNED_HEX

    async def persist_signed_transaction(
        self,
        operation: TronExecutionParameters,
        authorization: TronSigningAuthorization,
        payload: TronSignedPayload,
        verified: VerifiedTronSignedTransaction,
    ) -> bool:
        assert operation.source == self.source
        assert authorization.source == self.source
        assert payload.signer_id == _Signer.signer_id
        assert verified.transaction_id == _TRANSACTION_ID
        self.persisted = True
        return True

    async def record_signing_uncertain(
        self,
        operation: TronExecutionParameters,
        evidence_hash: str,
    ) -> None:
        assert operation.source == self.source
        assert len(evidence_hash) == 64
        self.signing_uncertain = True

    async def record_broadcast_attempt(
        self,
        operation: TronExecutionParameters,
        transaction_id: str,
        request_hash: str,
    ) -> TronBroadcastAttempt:
        assert operation.source == self.source
        return TronBroadcastAttempt(self.source, transaction_id, request_hash)

    async def record_broadcast_result(
        self,
        operation: TronExecutionParameters,
        attempt: TronBroadcastAttempt,
        result: TronBroadcastResult | None,
        *,
        uncertain: bool,
        error_code: str | None,
    ) -> None:
        assert operation.source == self.source
        assert attempt.source == self.source
        assert error_code is None
        self.broadcast_result = (result, uncertain)

    async def apply_settlement(
        self,
        operation: TronExecutionParameters,
        transaction_id: str,
        evidence: TronSolidifiedTransfer,
    ) -> None:
        del operation, transaction_id, evidence
        raise AssertionError("Settlement is not exercised by these tests")

    async def record_reconciliation_pending(
        self,
        operation: TronExecutionParameters,
        transaction_id: str,
    ) -> None:
        del operation, transaction_id
        raise AssertionError("Reconciliation is not exercised by these tests")

    async def record_manual_review(
        self,
        operation: TronExecutionParameters,
        reason_hash: str,
    ) -> None:
        del operation, reason_hash
        raise AssertionError("Manual review is not exercised by these tests")


class _BroadcastClient:
    async def broadcast_transaction(
        self,
        *,
        signed_transaction_hex: str,
        network_key: str,
        transaction_id: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> TronBroadcastResult:
        assert signed_transaction_hex == _SIGNED_HEX
        assert network_key == "tron_mainnet"
        assert transaction_id == _TRANSACTION_ID
        assert idempotency_key == _TRANSACTION_ID
        assert len(request_fingerprint) == 64
        return TronBroadcastResult(True, _TRANSACTION_ID, "deterministic mock")


class _TransferParser:
    def __init__(self, event: TronTransferEvent) -> None:
        self.event = event

    def transfer_events(
        self,
        transaction_info: TronTransactionInfo,
        *,
        block_id: str,
        expected_recipient: str | None = None,
    ) -> tuple[TronTransferEvent, ...]:
        del transaction_info, block_id, expected_recipient
        return (self.event,)


class _SolidifiedProviders:
    def __init__(self, info: TronTransactionInfo, block: TronBlock, event: TronTransferEvent):
        self.primary = _TransferParser(event)
        self.info = info
        self.block = block

    async def get_head(self, *, solidified: bool) -> TronBlock:
        del solidified
        return TronBlock(100, "head", ())

    async def get_block(
        self,
        number: int,
        *,
        solidified: bool = False,
    ) -> TronBlock:
        del number, solidified
        return self.block

    async def get_transaction_info_if_present(
        self,
        transaction_hash: str,
        *,
        solidified: bool = False,
    ) -> TronTransactionInfo | None:
        del transaction_hash, solidified
        return self.info


def _request(adapter: _Adapter) -> TronSigningRequest:
    source = adapter.source
    authorization = TronSigningAuthorization(
        source=source,
        intent_id=uuid4(),
        intent_fingerprint=adapter.operation.fingerprint,
        unsigned_transaction_hash="e" * 64,
        network_key=adapter.operation.network_key,
        contract_address=adapter.operation.contract_address,
        sender_address=adapter.operation.sender_address,
        recipient_address=adapter.operation.recipient_address,
        amount_base_units=adapter.operation.amount_base_units,
        call=adapter.call,
        maximum_fee_sun=adapter.operation.maximum_fee_sun,
    )
    return TronSigningRequest(
        authorization=authorization,
        unsigned_transaction={"raw_data": {}},
        call=adapter.call,
        maximum_fee_sun=adapter.operation.maximum_fee_sun,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    [
        CustomerWithdrawalSource(intent_id=uuid4()),
        TreasuryPayoutSource(fee_payout_id=uuid4()),
    ],
)
async def test_shared_core_signs_and_broadcasts_each_typed_source(
    source: CustomerWithdrawalSource | TreasuryPayoutSource,
) -> None:
    adapter = _Adapter(source)
    core = TronExecutionCore(adapter, verifier=_Verifier())
    request = _request(adapter)

    verified, persisted = await core.sign(
        source=source,
        signer=_Signer(),
        request=request,
    )
    result, attempt = await core.broadcast(
        source=source,
        client=_BroadcastClient(),
    )

    assert persisted is True
    assert adapter.persisted
    assert verified.transaction_id == _TRANSACTION_ID
    assert result.transaction_id == _TRANSACTION_ID
    assert attempt.source == source
    assert adapter.broadcast_result == (result, False)


@pytest.mark.asyncio
async def test_shared_core_never_retries_an_uncertain_signer_outcome() -> None:
    source = TreasuryPayoutSource(fee_payout_id=uuid4())
    adapter = _Adapter(source)
    core = TronExecutionCore(adapter, verifier=_Verifier())

    with pytest.raises(TronExecutionUncertain):
        await core.sign(
            source=source,
            signer=_Signer(error=TimeoutError("signer timeout")),
            request=_request(adapter),
        )

    assert adapter.signing_uncertain
    assert not adapter.persisted


@pytest.mark.asyncio
async def test_shared_core_reconciles_exact_solidified_transfer() -> None:
    block = TronBlock(
        99,
        "b" * 64,
        (
            TronBlockTransaction(
                _TRANSACTION_ID,
                (TRON_MAINNET_USDT_CONTRACT,),
            ),
        ),
    )
    info = TronTransactionInfo(
        transaction_hash=_TRANSACTION_ID,
        block_number=99,
        contract_address=TRON_MAINNET_USDT_CONTRACT,
        succeeded=True,
        logs=(),
    )
    event = TronTransferEvent(
        transaction_hash=_TRANSACTION_ID,
        event_index=0,
        block_number=99,
        block_id=block.block_id,
        event_topic=TRC20_TRANSFER_TOPIC,
        sender=_SENDER,
        recipient=_RECIPIENT,
        amount_base_units=_AMOUNT,
    )

    proof = await verify_solidified_transfer(
        providers=_SolidifiedProviders(info, block, event),
        transaction_id=_TRANSACTION_ID,
        sender_address=_SENDER,
        recipient_address=_RECIPIENT,
        amount_base_units=_AMOUNT,
    )

    assert proof.outcome == "confirmed"
    assert proof.transfer_event == event

    invalid_parser = _SolidifiedProviders(
        info,
        block,
        replace(event, event_topic="0" * 64),
    )
    with pytest.raises(TronExecutionError):
        await verify_solidified_transfer(
            providers=invalid_parser,
            transaction_id=_TRANSACTION_ID,
            sender_address=_SENDER,
            recipient_address=_RECIPIENT,
            amount_base_units=_AMOUNT,
        )
