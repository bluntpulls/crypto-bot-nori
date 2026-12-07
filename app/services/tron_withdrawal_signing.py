from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tronpy.keys import PublicKey, Signature
from tronpy.proto import tron_pb2
from tronpy.proto.transaction import calculate_txid_from_raw_data

from app.core import financial_execution
from app.core.config import Settings
from app.core.security import KeyVault
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
    validate_mainnet_trx_asset_identity,
    validate_mainnet_usdt_asset_identity,
)
from app.database.models import (
    SupportedNetwork,
    SupportedToken,
    TransferQuote,
    TronWithdrawalAuditEvent,
    TronWithdrawalIntent,
    TronWithdrawalSignedTransaction,
    WalletAddress,
)
from app.services.tron_execution_core import (
    CustomerWithdrawalSource,
    TronExecutionCore,
    TronExecutionUncertain,
    TronSignedPayload,
    TronSigningAuthorization,
    TronWithdrawalSigner,
    VerifiedTronSignedTransaction,
    signing_fingerprint,
)
from app.services.tron_wallet import validate_tron_address
from app.services.tron_withdrawal import (
    TronNativeCall,
    TronTransferCall,
    TronWithdrawalError,
    build_tron_withdrawal_call,
    validate_unsigned_tron_transfer,
)

_HEX_TRANSACTION = re.compile(r"(?:[0-9a-fA-F]{2})+\Z")
_MAX_SIGNED_TRANSACTION_BYTES = 128 * 1024


class TronSigningError(RuntimeError):
    """TRON signer returned an invalid or ambiguous result."""


class TronSignerUnavailable(TronSigningError):
    """No production TRON external signer is configured."""


class TronUnsignedTransactionProvider(Protocol):
    async def unsigned_transaction_for_transfer(
        self,
        *,
        call: TronTransferCall,
        sender_address: str,
        maximum_fee_sun: int,
    ) -> dict[str, object]: ...


class UnavailableTronWithdrawalSigner:
    """Production default until an external TRON signer is configured."""

    @property
    def signer_id(self) -> str:
        return "unavailable"

    async def sign_transaction(
        self,
        *,
        authorization: TronSigningAuthorization,
        unsigned_transaction: dict[str, Any],
    ) -> TronSignedPayload:
        del authorization, unsigned_transaction
        raise TronSignerUnavailable("No production TRON external signer is configured")


class TronSignedTransactionVerifier:
    """Verify signed transaction bytes against the exact approved TRC-20 call."""

    @classmethod
    def verify(
        cls,
        *,
        signed_transaction_hex: str,
        owner_address: str,
        call: TronTransferCall,
        maximum_fee_sun: int,
        expected_unsigned_transaction_hash: str | None = None,
        now_ms: int | None = None,
    ) -> VerifiedTronSignedTransaction:
        if call.network_key != TRON_MAINNET_NETWORK_KEY or call.contract_address != (
            TRON_MAINNET_NATIVE_CONTRACT_MARKER
            if isinstance(call, TronNativeCall)
            else TRON_MAINNET_USDT_CONTRACT
        ):
            raise TronSigningError("Signing request is not an allowed TRON Mainnet transfer")
        if (
            not isinstance(signed_transaction_hex, str)
            or _HEX_TRANSACTION.fullmatch(signed_transaction_hex) is None
            or len(signed_transaction_hex) // 2 > _MAX_SIGNED_TRANSACTION_BYTES
        ):
            raise TronSigningError("Signer returned malformed transaction bytes")
        serialized = bytes.fromhex(signed_transaction_hex)
        transaction = tron_pb2.Transaction()
        try:
            transaction.ParseFromString(serialized)
        except Exception as exc:
            raise TronSigningError("Signer returned an undecodable transaction") from exc
        if transaction.SerializeToString() != serialized:
            raise TronSigningError("Signer returned a non-canonical transaction encoding")
        if (
            transaction.raw_data.ref_block_num != 0
            or transaction.raw_data.data
            or transaction.raw_data.auths
            or transaction.raw_data.scripts
            or len(transaction.raw_data.contract) != 1
            or len(transaction.signature) != 1
            or len(transaction.signature[0]) != 65
        ):
            raise TronSigningError("Signer returned an unexpected transaction structure")

        contract = transaction.raw_data.contract[0]
        contract_type = tron_pb2.Transaction.Contract.ContractType.Name(contract.type)
        if (
            contract_type
            != (
                "TransferContract"
                if isinstance(call, TronNativeCall)
                else "TriggerSmartContract"
            )
            or contract.Permission_id != 0
            or contract.provider
            or contract.ContractName
        ):
            raise TronSigningError("Signer returned an unexpected TRON contract")
        if isinstance(call, TronNativeCall):
            transfer = tron_pb2.TransferContract()
            if (
                contract.parameter.type_url
                != "type.googleapis.com/protocol.TransferContract"
                or not contract.parameter.Unpack(transfer)
            ):
                raise TronSigningError("Signer returned malformed native transfer data")
            raw_contract = {
                "type": "TransferContract",
                "parameter": {
                    "type_url": contract.parameter.type_url,
                    "value": {
                        "owner_address": transfer.owner_address.hex(),
                        "to_address": transfer.to_address.hex(),
                        "amount": transfer.amount,
                    },
                },
            }
            raw_data: dict[str, Any] = {
                "ref_block_bytes": transaction.raw_data.ref_block_bytes.hex(),
                "ref_block_hash": transaction.raw_data.ref_block_hash.hex(),
                "expiration": transaction.raw_data.expiration,
                "timestamp": transaction.raw_data.timestamp,
                "contract": [raw_contract],
            }
        else:
            trigger = tron_pb2.TriggerSmartContract()
            if (
                contract.parameter.type_url
                != "type.googleapis.com/protocol.TriggerSmartContract"
                or not contract.parameter.Unpack(trigger)
            ):
                raise TronSigningError("Signer returned malformed smart-contract data")
            if trigger.call_value != 0 or trigger.call_token_value != 0 or trigger.token_id:
                raise TronSigningError(
                    "TRC-20 transaction contains an unexpected native transfer"
                )
            raw_data = {
                "ref_block_bytes": transaction.raw_data.ref_block_bytes.hex(),
                "ref_block_hash": transaction.raw_data.ref_block_hash.hex(),
                "expiration": transaction.raw_data.expiration,
                "timestamp": transaction.raw_data.timestamp,
                "fee_limit": transaction.raw_data.fee_limit,
                "contract": [
                    {
                        "type": "TriggerSmartContract",
                        "parameter": {
                            "type_url": contract.parameter.type_url,
                            "value": {
                                "owner_address": trigger.owner_address.hex(),
                                "contract_address": trigger.contract_address.hex(),
                                "data": trigger.data.hex(),
                                "call_value": trigger.call_value,
                            },
                        },
                    }
                ],
            }
        try:
            validate_unsigned_tron_transfer(
                {"raw_data": raw_data},
                owner_address=owner_address,
                call=call,
                now_ms=now_ms,
                maximum_fee_sun=maximum_fee_sun,
            )
        except TronWithdrawalError as exc:
            raise TronSigningError(
                "Signed transaction does not match the approved withdrawal"
            ) from exc
        unsigned_hash = calculate_txid_from_raw_data(raw_data)
        if (
            expected_unsigned_transaction_hash is not None
            and unsigned_hash != expected_unsigned_transaction_hash
        ):
            raise TronSigningError("Signed transaction changed the approved raw data")
        transaction_id = unsigned_hash
        try:
            signer_address = PublicKey.recover_from_msg_hash(
                bytes.fromhex(transaction_id),
                Signature(bytes(transaction.signature[0])),
            ).to_base58check_address()
            signer_address = validate_tron_address(signer_address)
            expected_owner = validate_tron_address(owner_address)
        except (TypeError, ValueError) as exc:
            raise TronSigningError("Signer signature is invalid") from exc
        if signer_address != expected_owner:
            raise TronSigningError("Signed transaction was not signed by the wallet owner")
        return VerifiedTronSignedTransaction(
            transaction_id=transaction_id,
            unsigned_transaction_hash=unsigned_hash,
            signed_transaction_hash=hashlib.sha256(serialized).hexdigest(),
            signer_address=signer_address,
            signed_transaction_hex=signed_transaction_hex.lower(),
        )


class TronSignedTransactionStore:
    """Persist signed bytes encrypted before any broadcast attempt."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    async def persist(
        self,
        *,
        intent_id: UUID,
        signer_id: str,
        authorization: TronSigningAuthorization,
        unsigned_transaction: dict[str, Any],
        signed_payload: TronSignedPayload,
        maximum_fee_sun: int,
        now_ms: int | None = None,
    ) -> TronWithdrawalSignedTransaction:
        if (
            not signer_id
            or len(signer_id) > 128
            or signed_payload.signer_id != signer_id
            or authorization.intent_id != intent_id
            or authorization.network_key != TRON_MAINNET_NETWORK_KEY
            or authorization.contract_address
            not in {
                TRON_MAINNET_NATIVE_CONTRACT_MARKER,
                TRON_MAINNET_USDT_CONTRACT,
            }
        ):
            raise TronSigningError("Signer identity or authorization does not match the intent")
        intent = await self.session.scalar(
            select(TronWithdrawalIntent)
            .where(TronWithdrawalIntent.id == intent_id)
            .with_for_update()
        )
        if intent is None:
            raise LookupError("TRON withdrawal intent was not found")
        if (
            intent.status != "SIGNING"
            or intent.intent_fingerprint != authorization.intent_fingerprint
            or intent.unsigned_transaction_hash is not None
            or intent.transaction_id is not None
            or intent.signed_transaction_hash is not None
        ):
            raise TronSigningError("Intent is not in a unique signing state")
        quote = await self.session.scalar(
            select(TransferQuote).where(TransferQuote.id == intent.quote_id)
        )
        if quote is None or quote.recipient_address is None:
            raise TronSigningError("Withdrawal quote identity is missing")
        network = await self.session.get(SupportedNetwork, quote.network_id)
        token = await self.session.get(SupportedToken, quote.asset_token_id)
        if network is None or token is None:
            raise TronSigningError("Withdrawal quote network or asset is missing")
        if not network.is_active or not token.is_active:
            raise TronSigningError(
                "Withdrawal route must be explicitly activated before signing"
            )
        if not network.is_active or not token.is_active:
            raise TronSigningError(
                "TRON Mainnet route must be explicitly activated before signing"
            )
        try:
            if token.symbol.upper() == "TRX":
                validate_mainnet_trx_asset_identity(
                    network_key=network.key,
                    network_family=network.network_family,
                    chain_id=network.chain_id,
                    is_testnet=network.is_testnet,
                    token_symbol=token.symbol.upper(),
                    token_kind=token.kind.value,
                    token_contract_address=token.contract_address,
                    token_decimals=token.decimals,
                )
            else:
                validate_mainnet_usdt_asset_identity(
                    network_key=network.key,
                    network_family=network.network_family,
                    chain_id=network.chain_id,
                    is_testnet=network.is_testnet,
                    token_symbol=token.symbol.upper(),
                    token_kind=token.kind.value,
                    token_contract_address=token.contract_address or "",
                    token_decimals=token.decimals,
                )
        except ValueError as exc:
            raise TronSigningError(
                "Withdrawal quote is not a supported TRON Mainnet asset"
            ) from exc
        sender = await self._wallet_address(quote.wallet_id)
        call = build_tron_withdrawal_call(
            network=network,
            token=token,
            recipient_address=quote.recipient_address,
            amount=Decimal(str(quote.amount)),
            quote_id=quote.id,
            wallet_id=quote.wallet_id,
        )
        if (
            sender != authorization.sender_address
            or call.recipient_address != authorization.recipient_address
            or call.amount_base_units != authorization.amount_base_units
            or call.contract_address != authorization.contract_address
        ):
            raise TronSigningError("Signer authorization differs from the saved intent")
        try:
            validate_unsigned_tron_transfer(
                unsigned_transaction,
                owner_address=sender,
                call=call,
                now_ms=now_ms,
                maximum_fee_sun=maximum_fee_sun,
            )
        except TronWithdrawalError as exc:
            raise TronSigningError("Unsigned transaction failed local validation") from exc
        unsigned_hash = calculate_txid_from_raw_data(unsigned_transaction["raw_data"])
        if unsigned_hash != authorization.unsigned_transaction_hash:
            raise TronSigningError("Signer authorization has a different unsigned transaction")
        verified = TronSignedTransactionVerifier.verify(
            signed_transaction_hex=signed_payload.signed_transaction_hex,
            owner_address=sender,
            call=call,
            maximum_fee_sun=maximum_fee_sun,
            expected_unsigned_transaction_hash=unsigned_hash,
            now_ms=now_ms,
        )
        vault = KeyVault(self.settings)
        ciphertext = vault.encrypt(verified.signed_transaction_hex)
        record = TronWithdrawalSignedTransaction(
            intent_id=intent.id,
            signer_id=signer_id,
            signing_request_fingerprint=signing_fingerprint(authorization),
            unsigned_transaction_hash=verified.unsigned_transaction_hash,
            signed_transaction_hash=verified.signed_transaction_hash,
            transaction_id=verified.transaction_id,
            encrypted_signed_transaction=ciphertext,
        )
        intent.unsigned_transaction_hash = verified.unsigned_transaction_hash
        intent.transaction_id = verified.transaction_id
        intent.signed_transaction_hash = verified.signed_transaction_hash
        intent.status = "SIGNED"
        self.session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state="SIGNING",
                to_state="SIGNED",
                actor=signer_id,
                evidence_hash=verified.signed_transaction_hash,
            )
        )
        await self.session.flush()
        self.session.add(record)
        await self.session.commit()
        await self.session.refresh(record)
        return record

    async def decrypt_for_broadcast(
        self,
        record: TronWithdrawalSignedTransaction,
    ) -> str:
        try:
            raw = KeyVault(self.settings).decrypt(record.encrypted_signed_transaction)
        except RuntimeError as exc:
            raise TronSigningError("Stored signed transaction cannot be decrypted") from exc
        if _HEX_TRANSACTION.fullmatch(raw) is None:
            raise TronSigningError("Stored signed transaction is malformed")
        if hashlib.sha256(bytes.fromhex(raw)).hexdigest() != record.signed_transaction_hash:
            raise TronSigningError("Stored signed transaction failed its integrity check")
        return raw.lower()

    async def _wallet_address(self, wallet_id: int) -> str:
        rows = list(
            (
                await self.session.scalars(
                    select(WalletAddress.address)
                    .join(
                        SupportedNetwork,
                        SupportedNetwork.id == WalletAddress.network_id,
                    )
                    .where(
                        WalletAddress.wallet_id == wallet_id,
                        SupportedNetwork.key.in_(
                            (TRON_MAINNET_NETWORK_KEY, "tron_shasta")
                        ),
                    )
                )
            ).all()
        )
        try:
            addresses = {validate_tron_address(address) for address in rows}
        except ValueError as exc:
            raise TronSigningError("Wallet contains an invalid TRON address") from exc
        if len(addresses) != 1:
            raise TronSigningError("Wallet does not have one unique TRON address")
        return addresses.pop()


class TronWithdrawalSigningService:
    """Default-deny signing orchestration; production signer wiring is unavailable."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        signer: TronWithdrawalSigner | None = None,
        unsigned_transaction_provider: TronUnsignedTransactionProvider | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        if signer is None:
            from app.core.treasury_infrastructure import signer_configuration_present

            if signer_configuration_present(settings):
                from app.services.tron_production_integrations import (
                    HttpProductionSignerTransport,
                    TreasuryProductionSigner,
                )

                signer = TreasuryProductionSigner(
                    settings,
                    HttpProductionSignerTransport(settings),
                )
            else:
                signer = UnavailableTronWithdrawalSigner()
        self.signer = signer
        if (
            unsigned_transaction_provider is None
            and settings.tron_mainnet_rpc_url
            and settings.tron_mainnet_secondary_rpc_url
        ):
            from app.blockchain.adapters.tron_withdrawal_resources import (
                TronMainnetTrc20ResourceProvider,
            )

            unsigned_transaction_provider = (
                TronMainnetTrc20ResourceProvider.from_settings(settings)
            )
        self.unsigned_transaction_provider = unsigned_transaction_provider

    async def sign_and_persist(
        self,
        *,
        intent_id: UUID,
        unsigned_transaction: dict[str, Any] | None = None,
        maximum_fee_sun: int | None = None,
        now_ms: int | None = None,
    ) -> TronWithdrawalSignedTransaction:
        financial_execution.assert_financial_execution_allowed(
            "TRON USDT withdrawal signing"
        )
        if isinstance(self.signer, UnavailableTronWithdrawalSigner):
            raise TronSignerUnavailable(
                "No production TRON external signer is configured"
            )
        store = TronSignedTransactionStore(self.session, self.settings)
        intent = await self.session.scalar(
            select(TronWithdrawalIntent)
            .where(TronWithdrawalIntent.id == intent_id)
            .with_for_update()
        )
        if intent is None:
            raise LookupError("TRON withdrawal intent was not found")
        if (
            intent.status != "APPROVED"
            or intent.operation_id is None
            or intent.unsigned_transaction_hash is not None
            or intent.transaction_id is not None
            or intent.signed_transaction_hash is not None
        ):
            raise TronSigningError("Withdrawal intent is not approved for one-time signing")
        signer_id = self.signer.signer_id
        if not isinstance(signer_id, str) or not signer_id.strip() or len(signer_id) > 128:
            raise TronSigningError("External signer identity is invalid")
        quote = await self.session.scalar(
            select(TransferQuote).where(TransferQuote.id == intent.quote_id)
        )
        network = (
            await self.session.get(SupportedNetwork, quote.network_id)
            if quote is not None
            else None
        )
        token = (
            await self.session.get(SupportedToken, quote.asset_token_id)
            if quote is not None
            else None
        )
        if (
            quote is None
            or network is None
            or token is None
            or quote.recipient_address is None
            or network.key != TRON_MAINNET_NETWORK_KEY
            or not network.is_active
            or not token.is_active
        ):
            raise TronSigningError(
                "Approved intent has no active supported Mainnet identity"
            )
        try:
            if token.symbol.upper() == "TRX":
                validate_mainnet_trx_asset_identity(
                    network_key=network.key,
                    network_family=network.network_family,
                    chain_id=network.chain_id,
                    is_testnet=network.is_testnet,
                    token_symbol=token.symbol.upper(),
                    token_kind=token.kind.value,
                    token_contract_address=token.contract_address,
                    token_decimals=token.decimals,
                )
            else:
                validate_mainnet_usdt_asset_identity(
                    network_key=network.key,
                    network_family=network.network_family,
                    chain_id=network.chain_id,
                    is_testnet=network.is_testnet,
                    token_symbol=token.symbol.upper(),
                    token_kind=token.kind.value,
                    token_contract_address=token.contract_address or "",
                    token_decimals=token.decimals,
                )
        except ValueError as exc:
            raise TronSigningError(
                "Approved intent does not match an allowed Mainnet asset"
            ) from exc
        from app.services.financial_ledger_service import FinancialLedgerService

        await FinancialLedgerService(self.session).verify_tron_withdrawal_reservation(
            operation_id=intent.operation_id,
            user_id=quote.user_id,
        )
        estimate = intent.resource_estimate
        if not isinstance(estimate, dict):
            raise TronSigningError("Approved intent has no persisted resource estimate")
        try:
            estimate_time = datetime.fromisoformat(str(estimate["observed_at"]))
            persisted_fee_cap = estimate["maximum_fee_sun"]
        except (KeyError, TypeError, ValueError):
            raise TronSigningError("Persisted resource estimate is malformed") from None
        now = datetime.now(UTC)
        if (
            estimate_time.tzinfo is None
            or now - estimate_time < timedelta(0)
            or now - estimate_time
            > timedelta(seconds=self.settings.tron_withdrawal_resource_max_age_seconds)
            or type(persisted_fee_cap) is not int
            or persisted_fee_cap <= 0
        ):
            raise TronSigningError("Persisted resource estimate is stale or invalid")
        if maximum_fee_sun is not None and maximum_fee_sun != persisted_fee_cap:
            raise TronSigningError("Caller fee ceiling differs from the persisted quote")
        maximum_fee_sun = persisted_fee_cap
        sender = await store._wallet_address(quote.wallet_id)
        call = build_tron_withdrawal_call(
            network=network,
            token=token,
            recipient_address=quote.recipient_address,
            amount=Decimal(str(quote.amount)),
            quote_id=quote.id,
            wallet_id=quote.wallet_id,
        )
        if unsigned_transaction is None:
            if self.unsigned_transaction_provider is None:
                raise TronSignerUnavailable(
                    "No dual-provider TRON transaction builder is configured"
                )
            unsigned_transaction = (
                await self.unsigned_transaction_provider.unsigned_transaction_for_transfer(
                    call=call,
                    sender_address=sender,
                    maximum_fee_sun=maximum_fee_sun,
                )
            )
        try:
            validate_unsigned_tron_transfer(
                unsigned_transaction,
                owner_address=sender,
                call=call,
                now_ms=now_ms,
                maximum_fee_sun=maximum_fee_sun,
            )
        except TronWithdrawalError as exc:
            raise TronSigningError("Unsigned transaction failed local validation") from exc
        unsigned_hash = calculate_txid_from_raw_data(unsigned_transaction["raw_data"])
        authorization = TronSigningAuthorization(
            source=CustomerWithdrawalSource(intent_id=intent.id),
            intent_id=intent.id,
            intent_fingerprint=intent.intent_fingerprint,
            unsigned_transaction_hash=unsigned_hash,
            network_key=TRON_MAINNET_NETWORK_KEY,
            contract_address=call.contract_address,
            sender_address=sender,
            recipient_address=call.recipient_address,
            amount_base_units=call.amount_base_units,
            call=call,
            maximum_fee_sun=maximum_fee_sun,
        )
        intent.status = "SIGNING"
        self.session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state="APPROVED",
                to_state="SIGNING",
                actor=signer_id,
                evidence_hash=signing_fingerprint(authorization),
            )
        )
        await self.session.commit()

        async def mark_uncertain() -> None:
            await self._set_state(
                intent_id=intent_id,
                expected_state="SIGNING",
                new_state="UNCERTAIN",
                actor=signer_id,
                evidence_hash=signing_fingerprint(authorization),
            )

        async def mark_manual_review() -> None:
            await self._set_state(
                intent_id=intent_id,
                expected_state="SIGNING",
                new_state="MANUAL_REVIEW",
                actor=signer_id,
                evidence_hash=signing_fingerprint(authorization),
            )

        async def persist(
            signed_payload: TronSignedPayload,
            _verified: VerifiedTronSignedTransaction,
        ) -> TronWithdrawalSignedTransaction:
            return await store.persist(
                intent_id=intent_id,
                signer_id=signer_id,
                authorization=authorization,
                unsigned_transaction=unsigned_transaction,
                signed_payload=signed_payload,
                maximum_fee_sun=maximum_fee_sun,
                now_ms=now_ms,
            )

        try:
            _, record = await TronExecutionCore.sign_once(
                source=CustomerWithdrawalSource(intent_id=intent_id),
                signer=self.signer,
                authorization=authorization,
                unsigned_transaction=unsigned_transaction,
                call=call,
                sender_address=sender,
                maximum_fee_sun=maximum_fee_sun,
                verifier=TronSignedTransactionVerifier,
                persist=persist,
                mark_uncertain=mark_uncertain,
                mark_manual_review=mark_manual_review,
                now_ms=now_ms,
            )
        except TronExecutionUncertain as exc:
            raise TronSigningError(str(exc)) from exc
        except (RuntimeError, ValueError):
            raise
        return record

    async def _set_state(
        self,
        *,
        intent_id: UUID,
        expected_state: str,
        new_state: str,
        actor: str,
        evidence_hash: str,
    ) -> None:
        intent = await self.session.scalar(
            select(TronWithdrawalIntent)
            .where(
                TronWithdrawalIntent.id == intent_id,
                TronWithdrawalIntent.status == expected_state,
            )
            .with_for_update()
        )
        if intent is None:
            raise TronSigningError("Withdrawal intent changed during signer processing")
        intent.status = new_state
        self.session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state=expected_state,
                to_state=new_state,
                actor=actor,
                evidence_hash=evidence_hash,
            )
        )
        await self.session.commit()
