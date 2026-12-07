from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.adapters.tron_mainnet_readonly import (
    TronBlock,
    TronBlockTransaction,
    TronMainnetProviderPair,
    TronNativeTransfer,
    TronProviderError,
    TronTransactionInfo,
)
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_NATIVE_EVENT_MARKER,
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_TRX_DECIMALS,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.core.tron_trc20 import TRC20_TRANSFER_TOPIC, TronTransferEvent
from app.database.enums import AssetKind
from app.database.models import (
    SupportedNetwork,
    SupportedToken,
    TronDepositAuditEvent,
    TronDepositObservation,
    TronDepositScanCursor,
    WalletAddress,
)
from app.services.tron_wallet import validate_tron_address

_OBSERVER_ACTOR = "tron-mainnet-observer"
_MAX_BATCH_BLOCKS = 1000
_ACTIVE_STATES = (
    "OBSERVED",
    "PENDING_CONFIRMATIONS",
    "CONFIRMED",
    "CREDIT_PENDING",
    "CREDIT_REVIEW_REQUIRED",
    "CREDITED",
)
_EVIDENCE_HASH = re.compile(r"[0-9a-f]{64}\Z")


class TronDepositConflict(RuntimeError):
    """Raised when persisted deposit evidence conflicts with provider observations."""


@dataclass(frozen=True)
class TronDepositScanResult:
    scanned_from: int
    scanned_through: int
    observations_created: int
    observations_confirmed: int
    observations_reorged: int
    requires_review: bool


@dataclass(frozen=True)
class _Identity:
    address: WalletAddress
    network: SupportedNetwork
    tokens: dict[str, SupportedToken]


@dataclass(frozen=True)
class _CursorSnapshot:
    next_block_number: int
    last_block_id: str | None
    requires_review: bool


@dataclass(frozen=True)
class _EventEvidence:
    transaction_hash: str
    event_index: int
    block_number: int
    block_id: str
    sender_address: str
    recipient_address: str
    amount_base_units: int
    token_symbol: str
    token_contract_address: str
    event_topic: str
    token_decimals: int
    confirmations: int
    solidified_block_number: int | None
    evidence_hash: str


@dataclass(frozen=True)
class _TransferMatch:
    sender_address: str
    recipient_address: str
    amount_base_units: int


@dataclass(frozen=True)
class _PendingConfirmation:
    observation_id: UUID
    evidence: _EventEvidence | None
    reorg_evidence_hash: str | None
    confirmations: int


class TronDepositObserver:
    """Persist read-only provider evidence; never credits balances or executes transfers."""

    def __init__(
        self,
        session: AsyncSession,
        providers: TronMainnetProviderPair,
    ) -> None:
        self.session = session
        self.providers = providers

    async def record_manual_review(
        self,
        observation_id: UUID,
        *,
        reviewer: str,
        evidence_hash: str,
    ) -> None:
        if not reviewer.strip() or len(reviewer) > 128 or reviewer == _OBSERVER_ACTOR:
            raise ValueError("Manual reviewer must be an identified non-observer actor")
        if _EVIDENCE_HASH.fullmatch(evidence_hash) is None:
            raise ValueError("Manual review evidence must be a SHA-256 digest")
        address_id = await self.session.scalar(
            select(TronDepositObservation.wallet_address_id).where(
                TronDepositObservation.id == observation_id
            )
        )
        if address_id is None:
            raise LookupError("TRON deposit observation was not found")
        identity = await self._load_identity(address_id)
        async with self.session.begin_nested():
            await self._lock_scan_identity(identity)
            observation = await self.session.scalar(
                select(TronDepositObservation)
                .where(TronDepositObservation.id == observation_id)
                .with_for_update()
            )
            if (
                observation is None
                or observation.wallet_address_id != identity.address.id
                or observation.state not in {"REORG_DETECTED", "MANUALLY_REVIEWED"}
            ):
                raise TronDepositConflict(
                    "Only a reorganization finding can be manually reviewed"
                )
            duplicate = await self.session.scalar(
                select(TronDepositAuditEvent.id).where(
                    TronDepositAuditEvent.observation_id == observation_id,
                    TronDepositAuditEvent.to_state == "MANUALLY_REVIEWED",
                    TronDepositAuditEvent.actor == reviewer,
                )
            )
            if duplicate is not None:
                raise TronDepositConflict("This reviewer has already recorded a review")
            old_state = observation.state
            observation.state = "MANUALLY_REVIEWED"
            observation.reviewed_at = datetime.now(UTC)
            self._add_audit(
                observation,
                from_state=old_state,
                to_state="MANUALLY_REVIEWED",
                evidence_hash=evidence_hash,
                actor=reviewer,
            )
            await self.session.flush()

    async def scan_address(
        self,
        wallet_address_id: int,
        *,
        initial_block: int = 0,
        batch_size: int = 100,
        transaction_page_size: int = 100,
    ) -> TronDepositScanResult:
        if type(wallet_address_id) is not int or wallet_address_id <= 0:
            raise ValueError("Wallet address ID must be a positive integer")
        if type(initial_block) is not int or initial_block < 0:
            raise ValueError("TRON deposit initial block must be a nonnegative integer")
        if type(batch_size) is not int or not 1 <= batch_size <= _MAX_BATCH_BLOCKS:
            raise ValueError(f"TRON deposit scan batch must be between 1 and {_MAX_BATCH_BLOCKS}")
        if type(transaction_page_size) is not int or not 1 <= transaction_page_size <= 1000:
            raise ValueError("TRON transaction page size must be between 1 and 1000")

        identity = await self._load_identity(wallet_address_id)
        cursor_row = await self.session.get(TronDepositScanCursor, wallet_address_id)
        cursor_snapshot = (
            _CursorSnapshot(
                cursor_row.next_block_number,
                cursor_row.last_block_id,
                cursor_row.requires_review,
            )
            if cursor_row is not None
            else None
        )
        start = cursor_snapshot.next_block_number if cursor_snapshot else initial_block
        last_block_id = cursor_snapshot.last_block_id if cursor_snapshot else None
        if cursor_snapshot is not None and cursor_snapshot.requires_review:
            raise TronDepositConflict("TRON deposit cursor is frozen for manual review")
        if cursor_snapshot is not None and (
            (start == 0 and last_block_id is not None)
            or (start > 0 and last_block_id is None)
        ):
            return await self._freeze_cursor_gap(identity, start, cursor_snapshot)

        full_head, solidified_head = await self._get_heads()
        if solidified_head.number > full_head.number:
            raise TronProviderError("Solidified TRON head is ahead of the full-node head")

        previous_block_id: str | None = None
        if start > 0 and last_block_id is not None:
            checkpoint_block = await self.providers.get_block(start - 1)
            if (
                checkpoint_block.number != start - 1
                or checkpoint_block.block_id != last_block_id
            ):
                return await self._freeze_for_reorg(
                    identity,
                    start=start,
                    cursor_snapshot=cursor_snapshot,
                    checkpoint_block_id=checkpoint_block.block_id,
                    expected_block_id=last_block_id,
                    affected_from=start - 1,
                )
            previous_block_id = checkpoint_block.block_id
        elif start > 0:
            checkpoint_block = await self.providers.get_block(start - 1)
            if checkpoint_block.number != start - 1:
                raise TronProviderError("TRON checkpoint anchor has an unexpected height")
            previous_block_id = checkpoint_block.block_id

        pending = await self._load_pending(identity.address.id)
        reorganization = await self._find_reorganized_observation(
            identity.address.id,
            solidified_head.number,
        )
        if reorganization is not None:
            changed_observation, canonical_block_id = reorganization
            return await self._freeze_for_reorg(
                identity,
                start=start,
                cursor_snapshot=cursor_snapshot,
                checkpoint_block_id=canonical_block_id,
                expected_block_id=changed_observation.block_id,
                affected_from=changed_observation.block_number,
            )
        pending_confirmations = await self._verify_pending(
            pending,
            full_head.number,
            solidified_head.number,
            identity.network.confirmations,
        )

        if start > full_head.number:
            return await self._persist_pending_only(
                identity,
                cursor_snapshot,
                pending_confirmations,
            )

        end = min(full_head.number, start + batch_size - 1)
        discovered: list[_EventEvidence] = []
        block_ids: dict[int, str] = {}
        for block_number in range(start, end + 1):
            block = await self.providers.get_block(block_number)
            if block.number != block_number:
                raise TronProviderError("Provider block number does not match the requested range")
            if block_number > 0 and (
                block.parent_hash is None
                or (
                    previous_block_id is not None
                    and block.parent_hash != previous_block_id
                )
            ):
                raise TronProviderError("TRON block parent hash does not match the preceding block")
            previous_block_id = block.block_id
            block_ids[block_number] = block.block_id
            for transaction in _paged_transactions(
                block.transactions,
                transaction_page_size,
            ):
                native_transfers = tuple(
                    transfer
                    for transfer in transaction.native_transfers
                    if transfer.recipient_address == identity.address.address
                    and transfer.owner_address != identity.address.address
                    and transfer.amount_sun > 0
                )
                has_usdt_transfer = (
                    TRON_MAINNET_USDT_CONTRACT in transaction.trigger_contract_addresses
                )
                if not native_transfers and not has_usdt_transfer:
                    continue
                transaction_info = await self.providers.get_transaction_info(
                    transaction.transaction_hash
                )
                if (
                    transaction_info.transaction_hash != transaction.transaction_hash
                    or transaction_info.block_number != block_number
                ):
                    raise TronProviderError(
                        "Provider transaction block does not match its containing block"
                    )
                if not transaction_info.succeeded:
                    continue
                confirmations = max(0, full_head.number - block_number + 1)
                finality_satisfied = (
                    confirmations >= identity.network.confirmations
                    and block_number <= solidified_head.number
                )

                for transfer in native_transfers:
                    solidified_block_number = None
                    if finality_satisfied:
                        await self._verify_solidified_candidate(
                            transaction,
                            transaction_info,
                            block,
                            solidified_head.number,
                            native_transfer=transfer,
                        )
                        solidified_block_number = solidified_head.number
                    evidence_facts: dict[str, Any] = {
                        "asset": "TRX",
                        "transaction_hash": transaction.transaction_hash,
                        "event_index": transfer.contract_index,
                        "block_number": block_number,
                        "block_id": block.block_id,
                        "sender": transfer.owner_address,
                        "recipient": transfer.recipient_address,
                        "amount_base_units": transfer.amount_sun,
                        "confirmations": confirmations,
                        "solidified_block_number": solidified_block_number,
                        "provider_ids": self._provider_ids(),
                    }
                    discovered.append(
                        _EventEvidence(
                            transaction_hash=transaction.transaction_hash,
                            event_index=transfer.contract_index,
                            block_number=block_number,
                            block_id=block.block_id,
                            sender_address=transfer.owner_address,
                            recipient_address=transfer.recipient_address,
                            amount_base_units=transfer.amount_sun,
                            token_symbol="TRX",
                            token_contract_address=TRON_MAINNET_NATIVE_CONTRACT_MARKER,
                            event_topic=TRON_MAINNET_NATIVE_EVENT_MARKER,
                            token_decimals=TRON_MAINNET_TRX_DECIMALS,
                            confirmations=confirmations,
                            solidified_block_number=solidified_block_number,
                            evidence_hash=_evidence_hash(evidence_facts),
                        )
                    )

                if has_usdt_transfer:
                    events = self.providers.primary.transfer_events(
                        transaction_info,
                        block_id=block.block_id,
                    )
                    for event in events:
                        if (
                            event.recipient != identity.address.address
                            or event.sender == identity.address.address
                        ):
                            continue
                        solidified_block_number = None
                        if finality_satisfied:
                            await self._verify_solidified_candidate(
                                transaction,
                                transaction_info,
                                block,
                                solidified_head.number,
                                transfer_event=event,
                            )
                            solidified_block_number = solidified_head.number
                        evidence_facts = {
                            "asset": "USDT",
                            "transaction_hash": event.transaction_hash,
                            "event_index": event.event_index,
                            "block_number": event.block_number,
                            "block_id": event.block_id,
                            "sender": event.sender,
                            "recipient": event.recipient,
                            "amount_base_units": event.amount_base_units,
                            "confirmations": confirmations,
                            "solidified_block_number": solidified_block_number,
                            "provider_ids": self._provider_ids(),
                        }
                        discovered.append(
                            _EventEvidence(
                                transaction_hash=event.transaction_hash,
                                event_index=event.event_index,
                                block_number=event.block_number,
                                block_id=event.block_id,
                                sender_address=event.sender,
                                recipient_address=event.recipient,
                                amount_base_units=event.amount_base_units,
                                token_symbol="USDT",
                                token_contract_address=TRON_MAINNET_USDT_CONTRACT,
                                event_topic=TRC20_TRANSFER_TOPIC,
                                token_decimals=TRON_MAINNET_USDT_DECIMALS,
                                confirmations=confirmations,
                                solidified_block_number=solidified_block_number,
                                evidence_hash=_evidence_hash(evidence_facts),
                            )
                        )

        if len(block_ids) != end - start + 1:
            raise TronProviderError("TRON scan range contains a missing block")
        return await self._persist_scan(
            identity,
            cursor_snapshot,
            start=start,
            end=end,
            end_block_id=block_ids[end],
            discovered=discovered,
            pending_confirmations=pending_confirmations,
        )

    async def _get_heads(self) -> tuple[TronBlock, TronBlock]:
        return await asyncio.gather(
            self.providers.get_head(solidified=False),
            self.providers.get_head(solidified=True),
        )

    async def _verify_solidified_candidate(
        self,
        transaction: TronBlockTransaction,
        transaction_info: TronTransactionInfo,
        full_block: TronBlock,
        solidified_head_number: int,
        *,
        native_transfer: TronNativeTransfer | None = None,
        transfer_event: TronTransferEvent | None = None,
    ) -> None:
        solidified_block, solidified_info = await asyncio.gather(
            self.providers.get_block(full_block.number, solidified=True),
            self.providers.get_transaction_info(
                transaction.transaction_hash,
                solidified=True,
            ),
        )
        solidified_transactions = [
            item
            for item in solidified_block.transactions
            if item.transaction_hash == transaction.transaction_hash
        ]
        if (
            solidified_block.number != full_block.number
            or solidified_block.block_id != full_block.block_id
            or solidified_info != transaction_info
            or len(solidified_transactions) != 1
            or solidified_info.transaction_hash != transaction.transaction_hash
            or solidified_info.block_number != full_block.number
            or not solidified_info.succeeded
        ):
            raise TronProviderError(
                "Full-node and solidified TRON transaction evidence conflicts"
            )
        solidified_transaction = solidified_transactions[0]
        if (
            native_transfer is not None
            and native_transfer not in solidified_transaction.native_transfers
        ):
            raise TronProviderError(
                "Solidified TRON block does not include the observed native transfer"
            )
        if transfer_event is not None and transfer_event not in (
            self.providers.primary.transfer_events(
                solidified_info,
                block_id=solidified_block.block_id,
            )
        ):
            raise TronProviderError(
                "Solidified TRON transaction does not include the observed token event"
            )
        if solidified_head_number < full_block.number:
            raise TronProviderError("TRON transaction is not present at the solidified head")

    async def _load_identity(self, wallet_address_id: int) -> _Identity:
        result = await self.session.execute(
            select(WalletAddress, SupportedNetwork)
            .join(SupportedNetwork, SupportedNetwork.id == WalletAddress.network_id)
            .where(WalletAddress.id == wallet_address_id)
        )
        row = result.one_or_none()
        if row is None:
            raise LookupError("TRON deposit wallet address is not registered")
        address, network = row
        token_rows = await self.session.scalars(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol.in_(("TRX", "USDT")),
            )
        )
        tokens = {token.symbol: token for token in token_rows}
        self._validate_identity(address, network, tokens)
        return _Identity(address, network, tokens)

    @staticmethod
    def _validate_identity(
        address: WalletAddress,
        network: SupportedNetwork,
        tokens: dict[str, SupportedToken],
    ) -> None:
        if (
            network.key != TRON_MAINNET_NETWORK_KEY
            or network.network_family != "tron"
            or network.chain_id is not None
            or network.is_testnet
            or network.is_active
            or network.confirmations < 1
            or set(tokens) != {"TRX", "USDT"}
        ):
            raise TronDepositConflict(
                "Only inactive, explicitly configured TRON Mainnet assets with a finality "
                "policy are allowed"
            )
        usdt = tokens["USDT"]
        trx = tokens["TRX"]
        if (
            usdt.kind != AssetKind.TRC20
            or usdt.contract_address != TRON_MAINNET_USDT_CONTRACT
            or usdt.decimals != TRON_MAINNET_USDT_DECIMALS
            or usdt.is_active
            or trx.kind != AssetKind.NATIVE
            or trx.contract_address is not None
            or trx.decimals != TRON_MAINNET_TRX_DECIMALS
            or trx.is_active
        ):
            raise TronDepositConflict(
                "TRON Mainnet token identity is not explicitly configured and inactive"
            )
        try:
            canonical_address = validate_tron_address(address.address)
        except ValueError as exc:
            raise TronDepositConflict("Registered TRON deposit address is invalid") from exc
        if canonical_address != address.address:
            raise TronDepositConflict("Registered TRON deposit address is not canonical")

    async def _load_pending(
        self,
        wallet_address_id: int,
    ) -> list[TronDepositObservation]:
        return list(
            (
                await self.session.scalars(
                    select(TronDepositObservation)
                    .where(
                        TronDepositObservation.wallet_address_id == wallet_address_id,
                        TronDepositObservation.state == "PENDING_CONFIRMATIONS",
                    )
                    .order_by(TronDepositObservation.block_number)
                )
            ).all()
        )

    async def _find_reorganized_observation(
        self,
        wallet_address_id: int,
        solidified_head_number: int,
    ) -> tuple[TronDepositObservation, str] | None:
        observations = await self.session.scalars(
            select(TronDepositObservation)
            .where(
                TronDepositObservation.wallet_address_id == wallet_address_id,
                TronDepositObservation.state.in_(_ACTIVE_STATES),
                TronDepositObservation.block_number <= solidified_head_number,
            )
            .order_by(
                TronDepositObservation.block_number,
                TronDepositObservation.id,
            )
        )
        canonical_blocks: dict[int, str] = {}
        for observation in observations:
            canonical_hash = canonical_blocks.get(observation.block_number)
            if canonical_hash is None:
                block = await self.providers.get_block(
                    observation.block_number,
                    solidified=True,
                )
                canonical_hash = block.block_id
                canonical_blocks[observation.block_number] = canonical_hash
            if canonical_hash != observation.block_id:
                return observation, canonical_hash
        return None

    async def _verify_pending(
        self,
        observations: list[TronDepositObservation],
        full_head_number: int,
        solidified_head_number: int,
        required_confirmations: int,
    ) -> list[_PendingConfirmation]:
        results: list[_PendingConfirmation] = []
        for observation in observations:
            confirmations = max(0, full_head_number - observation.block_number + 1)
            if confirmations < observation.confirmations:
                raise TronProviderError("TRON full-node confirmation count regressed")
            if (
                observation.block_number > solidified_head_number
                or confirmations < required_confirmations
            ):
                results.append(
                    _PendingConfirmation(
                        observation.id,
                        None,
                        None,
                        confirmations,
                    )
                )
                continue
            block, transaction_info = await self._get_solidified_event_evidence(
                observation.transaction_hash,
                observation.block_number,
            )
            if (
                block.block_id != observation.block_id
                or transaction_info is None
            ):
                facts: dict[str, Any] = {
                    "observation_id": str(observation.id),
                    "expected_block_id": observation.block_id,
                    "actual_block_id": block.block_id,
                    "provider_ids": self._provider_ids(),
                }
                results.append(
                    _PendingConfirmation(
                        observation.id,
                        None,
                        _evidence_hash(facts),
                        confirmations,
                    )
                )
                continue
            event = self._find_observed_event(
                block,
                transaction_info,
                block.block_id,
                observation,
            )
            if event is None:
                facts = {
                    "observation_id": str(observation.id),
                    "block_id": block.block_id,
                    "event_missing": True,
                    "provider_ids": self._provider_ids(),
                }
                results.append(
                    _PendingConfirmation(
                        observation.id,
                        None,
                        _evidence_hash(facts),
                        confirmations,
                    )
                )
                continue
            facts = {
                "observation_id": str(observation.id),
                "block_id": block.block_id,
                "solidified_block_number": solidified_head_number,
                "confirmations": confirmations,
                "required_confirmations": required_confirmations,
                "transaction_hash": observation.transaction_hash,
                "event_index": observation.event_index,
                "provider_ids": self._provider_ids(),
            }
            results.append(
                _PendingConfirmation(
                    observation.id,
                    _EventEvidence(
                        transaction_hash=observation.transaction_hash,
                        event_index=observation.event_index,
                        block_number=observation.block_number,
                        block_id=block.block_id,
                        sender_address=event.sender_address,
                        recipient_address=event.recipient_address,
                        amount_base_units=event.amount_base_units,
                        token_symbol=(
                            "TRX"
                            if observation.event_topic == TRON_MAINNET_NATIVE_EVENT_MARKER
                            else "USDT"
                        ),
                        token_contract_address=observation.token_contract_address,
                        event_topic=observation.event_topic,
                        token_decimals=observation.token_decimals,
                        confirmations=confirmations,
                        solidified_block_number=solidified_head_number,
                        evidence_hash=_evidence_hash(facts),
                    ),
                    None,
                    confirmations,
                )
            )
        return results

    async def _get_solidified_event_evidence(
        self,
        transaction_hash: str,
        block_number: int,
    ) -> tuple[TronBlock, TronTransactionInfo]:
        block, transaction_info = await self._get_solidified_block_and_info(
            transaction_hash,
            block_number,
        )
        return block, transaction_info

    async def _get_solidified_block_and_info(
        self,
        transaction_hash: str,
        block_number: int,
    ) -> tuple[TronBlock, TronTransactionInfo]:
        block, info = await asyncio.gather(
            self.providers.get_block(block_number, solidified=True),
            self.providers.get_transaction_info(transaction_hash, solidified=True),
        )
        return block, info

    def _find_observed_event(
        self,
        block: TronBlock,
        transaction_info: TronTransactionInfo,
        block_id: str,
        observation: TronDepositObservation,
    ) -> _TransferMatch | None:
        if (
            block.number != observation.block_number
            or transaction_info.transaction_hash != observation.transaction_hash
            or transaction_info.block_number != observation.block_number
            or not transaction_info.succeeded
        ):
            return None
        if observation.event_topic == TRON_MAINNET_NATIVE_EVENT_MARKER:
            transactions = [
                transaction
                for transaction in block.transactions
                if transaction.transaction_hash == observation.transaction_hash
            ]
            if len(transactions) != 1:
                return None
            for transfer in transactions[0].native_transfers:
                if (
                    transfer.contract_index == observation.event_index
                    and transfer.owner_address == observation.sender_address
                    and transfer.recipient_address == observation.recipient_address
                    and transfer.amount_sun == observation.amount_base_units
                ):
                    return _TransferMatch(
                        transfer.owner_address,
                        transfer.recipient_address,
                        transfer.amount_sun,
                    )
            return None
        events = self.providers.primary.transfer_events(
            transaction_info,
            block_id=block_id,
        )
        for event in events:
            if (
                event.transaction_hash == observation.transaction_hash
                and event.event_index == observation.event_index
                and event.sender == observation.sender_address
                and event.recipient == observation.recipient_address
                and event.amount_base_units == observation.amount_base_units
            ):
                return _TransferMatch(
                    event.sender,
                    event.recipient,
                    event.amount_base_units,
                )
        return None

    async def _freeze_for_reorg(
        self,
        identity: _Identity,
        *,
        start: int,
        cursor_snapshot: _CursorSnapshot | None,
        checkpoint_block_id: str,
        expected_block_id: str | None,
        affected_from: int,
    ) -> TronDepositScanResult:
        evidence_hash = _evidence_hash(
            {
                "wallet_address_id": identity.address.id,
                "affected_from_block": affected_from,
                "checkpoint_number": affected_from,
                "expected_block_id": expected_block_id,
                "actual_block_id": checkpoint_block_id,
                "provider_ids": self._provider_ids(),
            }
        )
        async with self.session.begin_nested():
            await self._lock_scan_identity(identity)
            cursor = await self._lock_cursor(identity.address.id)
            self._assert_cursor_unchanged(cursor, cursor_snapshot)
            if cursor is None:
                raise TronDepositConflict("Scan cursor disappeared during reorganization handling")
            cursor.requires_review = True
            result = await self.session.scalars(
                select(TronDepositObservation)
                .where(
                    TronDepositObservation.wallet_address_id == identity.address.id,
                    TronDepositObservation.block_number >= affected_from,
                    TronDepositObservation.state.in_(_ACTIVE_STATES),
                )
                .with_for_update()
            )
            reorged = 0
            for observation in result:
                old_state = observation.state
                self._mark_reorg(observation, evidence_hash)
                self._add_audit(
                    observation,
                    from_state=old_state,
                    to_state="REORG_DETECTED",
                    evidence_hash=evidence_hash,
                )
                reorged += 1
            await self.session.flush()
        return TronDepositScanResult(
            scanned_from=start,
            scanned_through=start - 1,
            observations_created=0,
            observations_confirmed=0,
            observations_reorged=reorged,
            requires_review=True,
        )

    async def _freeze_cursor_gap(
        self,
        identity: _Identity,
        start: int,
        cursor_snapshot: _CursorSnapshot,
    ) -> TronDepositScanResult:
        async with self.session.begin_nested():
            await self._lock_scan_identity(identity)
            cursor = await self._lock_cursor(identity.address.id)
            self._assert_cursor_unchanged(cursor, cursor_snapshot)
            if cursor is None:
                raise TronDepositConflict("TRON deposit cursor disappeared during gap review")
            cursor.requires_review = True
            await self.session.flush()
        return TronDepositScanResult(
            scanned_from=start,
            scanned_through=start - 1,
            observations_created=0,
            observations_confirmed=0,
            observations_reorged=0,
            requires_review=True,
        )

    async def _persist_pending_only(
        self,
        identity: _Identity,
        cursor_snapshot: _CursorSnapshot | None,
        pending_confirmations: list[_PendingConfirmation],
    ) -> TronDepositScanResult:
        confirmed, reorged = await self._apply_pending_confirmations(
            identity,
            cursor_snapshot,
            pending_confirmations,
        )
        return TronDepositScanResult(
            scanned_from=cursor_snapshot.next_block_number if cursor_snapshot else 0,
            scanned_through=(cursor_snapshot.next_block_number - 1) if cursor_snapshot else -1,
            observations_created=0,
            observations_confirmed=confirmed,
            observations_reorged=reorged,
            requires_review=bool(cursor_snapshot and cursor_snapshot.requires_review),
        )

    async def _persist_scan(
        self,
        identity: _Identity,
        cursor_snapshot: _CursorSnapshot | None,
        *,
        start: int,
        end: int,
        end_block_id: str,
        discovered: list[_EventEvidence],
        pending_confirmations: list[_PendingConfirmation],
    ) -> TronDepositScanResult:
        created = 0
        confirmed = 0
        reorged = 0
        async with self.session.begin_nested():
            await self._lock_scan_identity(identity)
            cursor = await self._lock_cursor(identity.address.id)
            if cursor is None:
                cursor = TronDepositScanCursor(
                    wallet_address_id=identity.address.id,
                    next_block_number=start,
                )
                self.session.add(cursor)
                await self.session.flush()
            self._assert_cursor_unchanged(cursor, cursor_snapshot, initial_block=start)
            if cursor.requires_review:
                raise TronDepositConflict("TRON deposit cursor is frozen for manual review")

            for evidence in discovered:
                observation = await self._find_observation(identity, evidence)
                was_confirmed = False
                if observation is None:
                    observation = self._new_observation(identity, evidence)
                    self.session.add(observation)
                    await self.session.flush()
                    self._add_audit(
                        observation,
                        from_state=None,
                        to_state="OBSERVED",
                        evidence_hash=evidence.evidence_hash,
                    )
                    created += 1
                    await self._transition_pending(observation, evidence)
                else:
                    was_confirmed = observation.state == "CONFIRMED"
                    self._assert_event_matches(observation, identity, evidence)
                    if observation.state in {"OBSERVED", "PENDING_CONFIRMATIONS"}:
                        await self._transition_pending(observation, evidence)
                if not was_confirmed and observation.state == "CONFIRMED":
                    confirmed += 1

            pending_confirmed, pending_reorged = await self._apply_pending_confirmations_locked(
                pending_confirmations
            )
            confirmed += pending_confirmed
            reorged += pending_reorged

            cursor.next_block_number = end + 1
            cursor.last_block_id = end_block_id
            await self.session.flush()

        return TronDepositScanResult(
            scanned_from=start,
            scanned_through=end,
            observations_created=created,
            observations_confirmed=confirmed,
            observations_reorged=reorged,
            requires_review=False,
        )

    async def _apply_pending_confirmations(
        self,
        identity: _Identity,
        cursor_snapshot: _CursorSnapshot | None,
        pending_confirmations: list[_PendingConfirmation],
    ) -> tuple[int, int]:
        async with self.session.begin_nested():
            await self._lock_scan_identity(identity)
            cursor = await self._lock_cursor(identity.address.id)
            if cursor is not None and cursor.requires_review:
                raise TronDepositConflict("TRON deposit cursor is frozen for manual review")
            self._assert_cursor_unchanged(cursor, cursor_snapshot)
            return await self._apply_pending_confirmations_locked(pending_confirmations)

    async def _apply_pending_confirmations_locked(
        self,
        pending_confirmations: list[_PendingConfirmation],
    ) -> tuple[int, int]:
        confirmed = 0
        reorged = 0
        for pending in pending_confirmations:
            observation = await self.session.scalar(
                select(TronDepositObservation)
                .where(TronDepositObservation.id == pending.observation_id)
                .with_for_update()
            )
            if observation is None or observation.state != "PENDING_CONFIRMATIONS":
                continue
            if pending.reorg_evidence_hash is not None:
                old_state = observation.state
                self._mark_reorg(observation, pending.reorg_evidence_hash)
                self._add_audit(
                    observation,
                    from_state=old_state,
                    to_state="REORG_DETECTED",
                    evidence_hash=pending.reorg_evidence_hash,
                )
                reorged += 1
                continue
            if pending.confirmations < observation.confirmations:
                raise TronProviderError("TRON observation confirmation count regressed")
            observation.confirmations = pending.confirmations
            if pending.evidence is None:
                continue
            await self._confirm_observation(observation, pending.evidence)
            confirmed += 1
        await self.session.flush()
        return confirmed, reorged

    async def _lock_scan_identity(self, identity: _Identity) -> None:
        token_rows = await self.session.scalars(
            select(SupportedToken)
            .where(SupportedToken.id.in_([token.id for token in identity.tokens.values()]))
            .with_for_update()
        )
        tokens = {token.symbol: token for token in token_rows}
        address = await self.session.scalar(
            select(WalletAddress)
            .where(WalletAddress.id == identity.address.id)
            .with_for_update()
        )
        network = await self.session.scalar(
            select(SupportedNetwork)
            .where(SupportedNetwork.id == identity.network.id)
            .with_for_update()
        )
        if (
            len(tokens) != len(identity.tokens)
            or address is None
            or network is None
        ):
            raise LookupError("TRON deposit identity changed during observation")
        self._validate_identity(address, network, tokens)

    async def _lock_cursor(self, wallet_address_id: int) -> TronDepositScanCursor | None:
        return await self.session.scalar(
            select(TronDepositScanCursor)
            .where(TronDepositScanCursor.wallet_address_id == wallet_address_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def _assert_cursor_unchanged(
        cursor: TronDepositScanCursor | None,
        snapshot: _CursorSnapshot | None,
        *,
        initial_block: int = 0,
    ) -> None:
        if snapshot is None:
            if cursor is not None and (
                cursor.next_block_number != initial_block or cursor.last_block_id is not None
            ):
                raise TronDepositConflict("Another scanner advanced the TRON deposit cursor")
            return
        if (
            cursor is None
            or cursor.next_block_number != snapshot.next_block_number
            or cursor.last_block_id != snapshot.last_block_id
            or cursor.requires_review != snapshot.requires_review
        ):
            raise TronDepositConflict("Another scanner advanced the TRON deposit cursor")

    async def _find_observation(
        self,
        identity: _Identity,
        evidence: _EventEvidence,
    ) -> TronDepositObservation | None:
        return await self.session.scalar(
            select(TronDepositObservation)
            .where(
                TronDepositObservation.network_id == identity.network.id,
                TronDepositObservation.transaction_hash == evidence.transaction_hash,
                TronDepositObservation.event_index == evidence.event_index,
                TronDepositObservation.token_contract_address
                == evidence.token_contract_address,
            )
            .with_for_update()
        )

    @staticmethod
    def _new_observation(identity: _Identity, evidence: _EventEvidence) -> TronDepositObservation:
        token = identity.tokens[evidence.token_symbol]
        return TronDepositObservation(
            id=uuid4(),
            network_id=identity.network.id,
            token_id=token.id,
            wallet_address_id=identity.address.id,
            transaction_hash=evidence.transaction_hash,
            event_index=evidence.event_index,
            token_contract_address=evidence.token_contract_address,
            event_topic=evidence.event_topic,
            block_number=evidence.block_number,
            block_id=evidence.block_id,
            sender_address=evidence.sender_address,
            recipient_address=evidence.recipient_address,
            amount_base_units=evidence.amount_base_units,
            token_decimals=evidence.token_decimals,
            state="OBSERVED",
            confirmations=evidence.confirmations,
            provider_agreement=True,
            evidence_hash=evidence.evidence_hash,
        )

    @staticmethod
    def _assert_event_matches(
        observation: TronDepositObservation,
        identity: _Identity,
        evidence: _EventEvidence,
    ) -> None:
        if (
            observation.wallet_address_id != identity.address.id
            or observation.network_id != identity.network.id
            or observation.token_id != identity.tokens[evidence.token_symbol].id
            or observation.token_contract_address != evidence.token_contract_address
            or observation.event_topic != evidence.event_topic
            or observation.token_decimals != evidence.token_decimals
            or observation.block_number != evidence.block_number
            or observation.block_id != evidence.block_id
            or observation.sender_address != evidence.sender_address
            or observation.recipient_address != evidence.recipient_address
            or observation.amount_base_units != evidence.amount_base_units
        ):
            raise TronDepositConflict(
                "Duplicate TRON deposit identity has conflicting immutable event data"
            )

    async def _transition_pending(
        self,
        observation: TronDepositObservation,
        evidence: _EventEvidence,
    ) -> None:
        if observation.state == "OBSERVED":
            observation.state = "PENDING_CONFIRMATIONS"
            observation.confirmations = evidence.confirmations
            observation.provider_agreement = True
            observation.evidence_hash = evidence.evidence_hash
            self._add_audit(
                observation,
                from_state="OBSERVED",
                to_state="PENDING_CONFIRMATIONS",
                evidence_hash=evidence.evidence_hash,
            )
        if evidence.solidified_block_number is not None:
            await self._confirm_observation(observation, evidence)

    async def _confirm_observation(
        self,
        observation: TronDepositObservation,
        evidence: _EventEvidence,
    ) -> None:
        if observation.state == "CONFIRMED":
            if observation.block_id != evidence.block_id:
                raise TronDepositConflict("Confirmed deposit block identity changed")
            return
        if observation.state != "PENDING_CONFIRMATIONS":
            return
        old_state = observation.state
        observation.state = "CONFIRMED"
        observation.confirmations = evidence.confirmations
        observation.solidified_block_number = evidence.solidified_block_number
        observation.provider_agreement = True
        observation.evidence_hash = evidence.evidence_hash
        observation.confirmed_at = datetime.now(UTC)
        self._add_audit(
            observation,
            from_state=old_state,
            to_state="CONFIRMED",
            evidence_hash=evidence.evidence_hash,
        )

    def _mark_reorg(self, observation: TronDepositObservation, evidence_hash: str) -> None:
        if observation.state in {"REORG_DETECTED", "REVERSED", "MANUALLY_REVIEWED"}:
            return
        observation.state = "REORG_DETECTED"
        observation.reorg_detected_at = datetime.now(UTC)
        observation.evidence_hash = evidence_hash

    def _add_audit(
        self,
        observation: TronDepositObservation,
        *,
        from_state: str | None,
        to_state: str,
        evidence_hash: str,
        actor: str = _OBSERVER_ACTOR,
    ) -> None:
        self.session.add(
            TronDepositAuditEvent(
                id=uuid4(),
                observation_id=observation.id,
                from_state=from_state,
                to_state=to_state,
                actor=actor,
                evidence_hash=evidence_hash,
                primary_provider_id=self.providers.primary.provider_id,
                secondary_provider_id=self.providers.secondary.provider_id,
            )
        )

    def _provider_ids(self) -> dict[str, str]:
        return {
            "primary": self.providers.primary.provider_id,
            "secondary": self.providers.secondary.provider_id,
        }


def _evidence_hash(facts: dict[str, Any]) -> str:
    encoded = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _paged_transactions(
    transactions: tuple[TronBlockTransaction, ...],
    page_size: int,
) -> Iterator[TronBlockTransaction]:
    for offset in range(0, len(transactions), page_size):
        yield from transactions[offset : offset + page_size]
