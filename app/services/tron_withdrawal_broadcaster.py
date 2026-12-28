from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import financial_execution
from app.core.config import Settings
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_TRX_DECIMALS,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
    validate_mainnet_trx_asset_identity,
    validate_mainnet_usdt_asset_identity,
)
from app.database.models import (
    SupportedNetwork,
    SupportedToken,
    TransferQuote,
    TronWithdrawalAuditEvent,
    TronWithdrawalBroadcastAttempt,
    TronWithdrawalIntent,
    TronWithdrawalSignedTransaction,
)
from app.services.tron_execution_core import (
    CustomerWithdrawalSource,
    TronBroadcastClient,
    TronBroadcastResult,
    TronExecutionCore,
    TronExecutionUncertain,
)
from app.services.tron_withdrawal import build_tron_withdrawal_call
from app.services.tron_withdrawal_signing import (
    TronSignedTransactionStore,
    TronSignedTransactionVerifier,
    TronSigningError,
)


class TronBroadcastError(RuntimeError):
    """TRON broadcast could not be established safely."""


class TronBroadcastUncertain(TronBroadcastError):
    """A signed transaction may have reached a provider; never rebroadcast blindly."""


class LocalTronMainnetBroadcastClient:
    """Broadcast a durably signed customer withdrawal through the configured Mainnet RPC."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def broadcast_transaction(
        self,
        *,
        signed_transaction_hex: str,
        network_key: str,
        transaction_id: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> TronBroadcastResult:
        del idempotency_key, request_fingerprint
        financial_execution.assert_mainnet_broadcast_allowed(
            "TRON Mainnet customer broadcast"
        )
        if network_key != TRON_MAINNET_NETWORK_KEY:
            raise TronBroadcastError("Local TRON broadcast is limited to Mainnet")
        import httpx

        endpoint = self.settings.tron_mainnet_rpc_url.rstrip("/") + "/wallet/broadcasthex"
        headers = {}
        api_key = self.settings.tron_mainnet_api_key.get_secret_value().strip()
        if api_key:
            headers["TRON-PRO-API-KEY"] = api_key
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(
                    endpoint,
                    headers=headers,
                    json={"transaction": signed_transaction_hex},
                )
        except httpx.RequestError as exc:
            raise TronBroadcastUncertain(
                "TRON Mainnet broadcast outcome is uncertain"
            ) from exc
        payload = response.json() if response.content else {}
        accepted = bool(payload.get("result") is True)
        returned_id = payload.get("txid") or transaction_id
        return TronBroadcastResult(
            accepted=accepted,
            transaction_id=str(returned_id) if returned_id else None,
            response_evidence=response.text[:500],
            outcome="accepted" if accepted else "rejected",
        )


class UnavailableTronBroadcastClient:
    async def broadcast_transaction(
        self,
        *,
        signed_transaction_hex: str,
        network_key: str,
        transaction_id: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> TronBroadcastResult:
        del (
            signed_transaction_hex,
            network_key,
            transaction_id,
            idempotency_key,
            request_fingerprint,
        )
        raise TronBroadcastError("No production TRON broadcast provider is configured")


class TronWithdrawalBroadcaster:
    """One-shot broadcaster; the transaction identity is durable before network I/O."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        client: TronBroadcastClient | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        if client is None:
            from app.core.treasury_infrastructure import (
                broadcaster_configuration_present,
            )

            if broadcaster_configuration_present(settings):
                from app.services.tron_production_integrations import (
                    HttpProductionBroadcasterTransport,
                    TreasuryProductionBroadcaster,
                )

                client = TreasuryProductionBroadcaster(
                    settings,
                    HttpProductionBroadcasterTransport(settings),
                )
            elif (
                getattr(settings, "custodial_enabled", False)
                and getattr(settings, "mainnet_broadcast_enabled", False)
                and str(getattr(settings, "tron_mainnet_rpc_url", "")).strip()
            ):
                client = LocalTronMainnetBroadcastClient(settings)
            else:
                client = UnavailableTronBroadcastClient()
        self.client = client

    async def broadcast(self, *, intent_id: UUID) -> TronWithdrawalBroadcastAttempt:
        financial_execution.assert_financial_execution_allowed(
            "TRON USDT transaction broadcast"
        )
        intent = await self.session.scalar(
            select(TronWithdrawalIntent)
            .where(TronWithdrawalIntent.id == intent_id)
            .with_for_update()
        )
        if intent is None:
            raise LookupError("TRON withdrawal intent was not found")
        if (
            intent.status != "SIGNED"
            or intent.operation_id is None
            or not intent.transaction_id
            or not intent.unsigned_transaction_hash
            or not intent.signed_transaction_hash
        ):
            raise TronBroadcastError("Withdrawal intent is not durably signed")
        if await self.session.scalar(
            select(TronWithdrawalBroadcastAttempt.id).where(
                TronWithdrawalBroadcastAttempt.intent_id == intent.id
            )
        ) is not None:
            raise TronBroadcastUncertain(
                "A broadcast attempt already exists; reconciliation is required"
            )
        record = await self.session.scalar(
            select(TronWithdrawalSignedTransaction).where(
                TronWithdrawalSignedTransaction.intent_id == intent.id
            )
        )
        quote = await self.session.scalar(
            select(TransferQuote).where(TransferQuote.id == intent.quote_id)
        )
        if record is None or quote is None or quote.recipient_address is None:
            raise TronBroadcastError("Durable signed transaction identity is incomplete")
        network = await self.session.get(SupportedNetwork, quote.network_id)
        token = await self.session.get(SupportedToken, quote.asset_token_id)
        if (
            network is None
            or token is None
            or network.key != TRON_MAINNET_NETWORK_KEY
            or not network.is_active
            or not token.is_active
            or record.transaction_id != intent.transaction_id
            or record.unsigned_transaction_hash != intent.unsigned_transaction_hash
            or record.signed_transaction_hash != intent.signed_transaction_hash
        ):
            raise TronBroadcastError(
                "Signed transaction no longer matches an active Mainnet route"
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
            raise TronBroadcastError(
                "Signed transaction asset identity is not supported"
            ) from exc
        from app.services.financial_ledger_service import FinancialLedgerService

        await FinancialLedgerService(self.session).verify_tron_withdrawal_reservation(
            operation_id=intent.operation_id,
            user_id=quote.user_id,
        )
        estimate = intent.resource_estimate
        try:
            maximum_fee_sun = estimate["maximum_fee_sun"]
            if type(maximum_fee_sun) is not int or maximum_fee_sun <= 0:
                raise ValueError
        except (TypeError, ValueError, KeyError):
            raise TronBroadcastError("Signed withdrawal has no valid fee ceiling") from None

        store = TronSignedTransactionStore(self.session, self.settings)
        signed_hex = await store.decrypt_for_broadcast(record)
        owner = await store._wallet_address(quote.wallet_id)
        call = build_tron_withdrawal_call(
            network=network,
            token=token,
            recipient_address=quote.recipient_address,
            amount=quote.amount,
            quote_id=quote.id,
            wallet_id=quote.wallet_id,
        )
        try:
            verified = TronSignedTransactionVerifier.verify(
                signed_transaction_hex=signed_hex,
                owner_address=owner,
                call=call,
                maximum_fee_sun=maximum_fee_sun,
                expected_unsigned_transaction_hash=intent.unsigned_transaction_hash,
            )
        except TronSigningError as exc:
            raise TronBroadcastError(
                "Persisted signature does not match the approved withdrawal"
            ) from exc
        if (
            verified.transaction_id != intent.transaction_id
            or verified.signed_transaction_hash != intent.signed_transaction_hash
            or call.contract_address
            != (
                TRON_MAINNET_NATIVE_CONTRACT_MARKER
                if token.symbol.upper() == "TRX"
                else TRON_MAINNET_USDT_CONTRACT
            )
            or (
                token.symbol.upper() == "TRX"
                and token.decimals != TRON_MAINNET_TRX_DECIMALS
            )
            or (
                token.symbol.upper() == "USDT"
                and token.decimals != TRON_MAINNET_USDT_DECIMALS
            )
        ):
            raise TronBroadcastError("Persisted transaction identity failed verification")

        async def record_attempt(
            request_hash: str,
        ) -> TronWithdrawalBroadcastAttempt:
            attempt = TronWithdrawalBroadcastAttempt(
                id=uuid4(),
                intent_id=intent.id,
                transaction_id=intent.transaction_id or "",
                status="started",
                request_hash=request_hash,
            )
            self.session.add(attempt)
            intent.status = "SUBMITTED"
            self.session.add(
                TronWithdrawalAuditEvent(
                    intent_id=intent.id,
                    from_state="SIGNED",
                    to_state="SUBMITTED",
                    actor="tron-withdrawal-broadcaster",
                    evidence_hash=request_hash,
                )
            )
            await self.session.commit()
            return attempt

        async def finish_attempt(
            attempt: TronWithdrawalBroadcastAttempt,
            result: TronBroadcastResult | None,
            uncertain: bool,
            error_code: str | None,
        ) -> None:
            response_hash = (
                hashlib.sha256(
                    json.dumps(
                        {
                            "accepted": result.accepted,
                            "transaction_id": result.transaction_id,
                            "response_evidence": result.response_evidence,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                if result is not None
                else None
            )
            await self._finish_attempt(
                attempt_id=attempt.id,
                status="uncertain" if uncertain else "accepted",
                error_code=error_code,
                response_hash=response_hash,
            )

        try:
            _, attempt = await TronExecutionCore.broadcast_once(
                source=CustomerWithdrawalSource(intent_id=intent.id),
                network_key=network.key,
                transaction_id=intent.transaction_id,
                signed_transaction_hex=signed_hex,
                client=self.client,
                record_attempt=record_attempt,
                finish_attempt=finish_attempt,
            )
        except TronExecutionUncertain as exc:
            raise TronBroadcastUncertain(str(exc)) from exc
        return await self.session.get(TronWithdrawalBroadcastAttempt, attempt.id)

    async def _finish_attempt(
        self,
        *,
        attempt_id: UUID,
        status: str,
        error_code: str | None,
        response_hash: str | None,
    ) -> None:
        attempt = await self.session.scalar(
            select(TronWithdrawalBroadcastAttempt)
            .where(TronWithdrawalBroadcastAttempt.id == attempt_id)
            .with_for_update()
        )
        if attempt is None or attempt.status != "started":
            raise TronBroadcastError("Durable broadcast attempt changed unexpectedly")
        attempt.status = status
        attempt.error_code = error_code
        attempt.response_hash = response_hash
        attempt.finished_at = datetime.now(UTC)
        if status == "uncertain":
            intent = await self.session.scalar(
                select(TronWithdrawalIntent)
                .where(TronWithdrawalIntent.id == attempt.intent_id)
                .with_for_update()
            )
            if intent is None:
                raise TronBroadcastError("Withdrawal intent disappeared during broadcast")
            if intent.status == "SUBMITTED":
                intent.status = "UNCERTAIN"
                self.session.add(
                    TronWithdrawalAuditEvent(
                        intent_id=intent.id,
                        from_state="SUBMITTED",
                        to_state="UNCERTAIN",
                        actor="tron-withdrawal-broadcaster",
                        evidence_hash=response_hash or attempt.request_hash,
                    )
                )
        await self.session.commit()
