from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID

import httpx
import rlp
from eth_account import Account
from web3 import Web3
from web3.exceptions import TransactionNotFound

from app.blockchain.adapters.base import BroadcastResult, FeeEstimate
from app.blockchain.adapters.evm import EvmAdapter
from app.blockchain.adapters.evm_token_metadata import decode_erc20_symbol
from app.core import financial_execution
from app.core.config import Settings
from app.core.mainnet_networks import EVM_MAINNET_NETWORKS
from app.database.enums import AssetKind
from app.services.ethereum_signing_provider import (
    EthereumSigningProvider,
    RemoteEthereumSigningProvider,
)
from app.services.mainnet_asset_registry import (
    asset_route_for,
    asset_route_matches,
    assets_for_network,
)

_HASH32 = re.compile(r"0x[0-9a-fA-F]{64}\Z")
_BROADCAST_IDS = count(1)


@dataclass(frozen=True)
class EthereumWithdrawalObservation:
    original_transaction: dict[str, Any] | None
    replacement_transaction: dict[str, Any] | None
    latest_block: int
    nonce_consumed: bool
    absent_from_all_configured_mempools: bool
    replacement_scan_complete: bool


class EthereumMainnetWithdrawalAdapter(EvmAdapter):
    """EVM signing and one-shot broadcasting for reviewed Mainnet withdrawals."""

    network_key = "ethereum_mainnet"
    chain_id = 1
    native_symbol = "ETH"

    def __init__(
        self,
        settings: Settings,
        signing_provider: EthereumSigningProvider | None = None,
        *,
        network_key: str = "ethereum",
    ) -> None:
        network_identity = next(
            (
                (db_key, chain_id, native_symbol)
                for db_key, (
                    rpc_key,
                    chain_id,
                    native_symbol,
                ) in EVM_MAINNET_NETWORKS.items()
                if rpc_key == network_key
            ),
            None,
        )
        if network_identity is None:
            raise ValueError("Unsupported EVM Mainnet withdrawal network")
        db_key, chain_id, native_symbol = network_identity
        endpoints = settings.mainnet_rpc_urls_for(network_key)
        if not endpoints:
            raise ValueError(f"{db_key} primary RPC is not configured")
        self.settings = settings
        self.rpc_network_key = network_key
        self.network_key = db_key
        self._rpc_endpoints = endpoints
        self.signing_provider = (
            signing_provider
            if signing_provider is not None
            else (
                RemoteEthereumSigningProvider.from_settings(settings)
                if network_key == "ethereum"
                else RemoteEthereumSigningProvider.from_evm_settings(
                    settings,
                    network_key,
                )
            )
        )
        self.rpc_url = endpoints[0]
        self.chain_id = chain_id
        self.native_symbol = native_symbol
        self._w3 = Web3(
            Web3.HTTPProvider(
                self.rpc_url,
                request_kwargs={"timeout": settings.mainnet_rpc_timeout_seconds},
            )
        )
        self._secondary_w3 = (
            Web3(
                Web3.HTTPProvider(
                    endpoints[1],
                    request_kwargs={
                        "timeout": settings.mainnet_rpc_timeout_seconds
                    },
                )
            )
            if len(endpoints) > 1
            else None
        )

    def _run(self, func, *args, **kwargs):
        if self._rpc_endpoints != self.settings.mainnet_rpc_urls_for(
            self.rpc_network_key
        ):
            raise RuntimeError("EVM Mainnet RPC configuration changed")
        return asyncio.to_thread(func, *args, **kwargs)

    async def verify_network_identity(self) -> None:
        chain_id = await self._run(lambda: self._w3.eth.chain_id)
        if chain_id != self.chain_id:
            raise RuntimeError("EVM Mainnet RPC returned the wrong chain ID")

    async def estimate_fee(
        self,
        *,
        from_address: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 18,
    ) -> FeeEstimate:
        await self.verify_network_identity()
        return await super().estimate_fee(
            from_address=from_address,
            to_address=to_address,
            value=value,
            token_contract=token_contract,
            token_decimals=token_decimals,
        )

    async def observe_withdrawal(
        self,
        *,
        sender: str,
        nonce: int,
        signed_transaction_hash: str,
        broadcast_start_block: int | None,
    ) -> EthereumWithdrawalObservation:
        if self._rpc_endpoints != self.settings.mainnet_rpc_urls_for(
            self.rpc_network_key
        ):
            raise RuntimeError("EVM Mainnet RPC configuration changed")
        sender = self.validate_address(sender)
        if (
            isinstance(nonce, bool)
            or not isinstance(nonce, int)
            or nonce < 0
            or not _HASH32.fullmatch(signed_transaction_hash)
        ):
            raise ValueError("Persisted EVM transaction recovery identity is invalid")
        await self.verify_network_identity()
        original = await self._get_transaction(
            self._w3,
            signed_transaction_hash,
        )
        latest_block = await self.get_latest_block()
        if original is not None:
            return EthereumWithdrawalObservation(
                original_transaction=original,
                replacement_transaction=None,
                latest_block=latest_block,
                nonce_consumed=False,
                absent_from_all_configured_mempools=False,
                replacement_scan_complete=True,
            )

        latest_nonce = await self._run(
            self._w3.eth.get_transaction_count,
            sender,
            "latest",
        )
        pending_nonce = await self._run(
            self._w3.eth.get_transaction_count,
            sender,
            "pending",
        )
        if latest_nonce > nonce:
            if (
                broadcast_start_block is None
                or broadcast_start_block > latest_block
                or latest_block - broadcast_start_block
                > self.settings.ethereum_withdrawal_recovery_max_scan_blocks
            ):
                return EthereumWithdrawalObservation(
                    original_transaction=None,
                    replacement_transaction=None,
                    latest_block=latest_block,
                    nonce_consumed=True,
                    absent_from_all_configured_mempools=False,
                    replacement_scan_complete=False,
                )
            replacement = await self._find_transaction_by_sender_nonce(
                sender=sender,
                nonce=nonce,
                start_block=broadcast_start_block,
                latest_block=latest_block,
            )
            replacement_hash = (
                self._transaction_hash(replacement)
                if replacement is not None
                else None
            )
            if (
                replacement is not None
                and replacement_hash is not None
                and replacement_hash.lower() == signed_transaction_hash.lower()
            ):
                return EthereumWithdrawalObservation(
                    original_transaction=replacement,
                    replacement_transaction=None,
                    latest_block=latest_block,
                    nonce_consumed=False,
                    absent_from_all_configured_mempools=False,
                    replacement_scan_complete=True,
                )
            return EthereumWithdrawalObservation(
                original_transaction=None,
                replacement_transaction=replacement,
                latest_block=latest_block,
                nonce_consumed=True,
                absent_from_all_configured_mempools=False,
                replacement_scan_complete=True,
            )
        if self._secondary_w3 is None:
            return EthereumWithdrawalObservation(
                original_transaction=None,
                replacement_transaction=None,
                latest_block=latest_block,
                nonce_consumed=False,
                absent_from_all_configured_mempools=(
                    latest_nonce <= nonce and pending_nonce <= nonce
                ),
                replacement_scan_complete=True,
            )

        secondary_chain_id = await asyncio.to_thread(
            lambda: self._secondary_w3.eth.chain_id
        )
        if secondary_chain_id != self.chain_id:
            raise RuntimeError(
                "Configured secondary EVM RPC returned the wrong chain ID"
            )
        secondary_original = await self._get_transaction(
            self._secondary_w3,
            signed_transaction_hash,
        )
        secondary_latest_nonce = await asyncio.to_thread(
            self._secondary_w3.eth.get_transaction_count,
            sender,
            "latest",
        )
        secondary_pending_nonce = await asyncio.to_thread(
            self._secondary_w3.eth.get_transaction_count,
            sender,
            "pending",
        )
        if (
            secondary_original is None
            and latest_nonce <= nonce
            and pending_nonce <= nonce
            and secondary_latest_nonce <= nonce
            and secondary_pending_nonce <= nonce
        ):
            return EthereumWithdrawalObservation(
                original_transaction=None,
                replacement_transaction=None,
                latest_block=latest_block,
                nonce_consumed=False,
                absent_from_all_configured_mempools=True,
                replacement_scan_complete=True,
            )
        return EthereumWithdrawalObservation(
            original_transaction=secondary_original,
            replacement_transaction=None,
            latest_block=latest_block,
            nonce_consumed=secondary_latest_nonce > nonce
            or secondary_pending_nonce > nonce,
            absent_from_all_configured_mempools=False,
            replacement_scan_complete=True,
        )

    async def _get_transaction(
        self,
        provider: Web3,
        tx_hash: str,
    ) -> dict[str, Any] | None:
        try:
            transaction = await asyncio.to_thread(
                provider.eth.get_transaction,
                tx_hash,
            )
        except TransactionNotFound:
            return None
        return dict(transaction) if transaction is not None else None

    @staticmethod
    def _transaction_hash(transaction: dict[str, Any]) -> str | None:
        value = transaction.get("hash")
        if isinstance(value, str) and value.startswith("0x"):
            return value
        if isinstance(value, (bytes, bytearray)):
            return Web3.to_hex(value)
        return None

    async def _find_transaction_by_sender_nonce(
        self,
        *,
        sender: str,
        nonce: int,
        start_block: int,
        latest_block: int,
    ) -> dict[str, Any] | None:
        for block_number in range(start_block, latest_block + 1):
            block = await self._run(
                self._w3.eth.get_block,
                block_number,
                True,
            )
            for transaction in block.get("transactions", ()):
                candidate = dict(transaction)
                candidate_sender = candidate.get("from")
                candidate_nonce = candidate.get("nonce")
                if (
                    isinstance(candidate_sender, str)
                    and candidate_sender.lower() == sender.lower()
                    and candidate_nonce == nonce
                ):
                    return candidate
        return None

    async def send_transaction(
        self,
        *,
        operation_id: UUID,
        from_address: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 18,
        maximum_fee_native: Decimal | None = None,
        on_signed: Callable[[str, int | None, str | None], Awaitable[None]]
        | None = None,
        on_broadcast_attempt: Callable[[int], Awaitable[None]] | None = None,
        execution_settings: Settings | None = None,
    ) -> BroadcastResult:
        financial_execution.assert_financial_execution_allowed(
            "EVM Mainnet withdrawal broadcast"
        )
        if (
            execution_settings is None
            or execution_settings.mainnet_rpc_urls_for(self.rpc_network_key)[0]
            != self.rpc_url
        ):
            raise ValueError("EVM Mainnet execution settings do not match")
        if not callable(on_signed) or not callable(on_broadcast_attempt):
            raise ValueError("Persisted signing and broadcast callbacks are required")
        if self.signing_provider is None:
            raise RuntimeError(
                "External EVM signing service is not configured"
            )
        if (
            not isinstance(value, Decimal)
            or not value.is_finite()
            or value <= 0
            or not isinstance(maximum_fee_native, Decimal)
            or not maximum_fee_native.is_finite()
            or maximum_fee_native < 0
        ):
            raise ValueError("EVM Mainnet withdrawal amounts are invalid")

        sender = self.validate_address(from_address)
        recipient = self.validate_address(to_address)
        route = None
        contract = None
        if token_contract is not None:
            contract = self.validate_address(token_contract)
            route = next(
                (
                    asset
                    for asset in assets_for_network(
                        self.rpc_network_key,
                        self.settings,
                    )
                    if asset_route_matches(
                        asset,
                        kind=AssetKind.ERC20,
                        contract_address=contract,
                        decimals=token_decimals,
                    )
                ),
                None,
            )
            if route is None:
                raise ValueError("EVM token is not an enabled configured asset")
            await self.verify_network_identity()
            code = await self._run(self._w3.eth.get_code, contract)
            if not code:
                raise ValueError("Configured Ethereum token has no contract code")
            token = self._w3.eth.contract(
                address=contract,
                abi=[
                    {
                        "constant": True,
                        "inputs": [],
                        "name": "decimals",
                        "outputs": [{"name": "", "type": "uint8"}],
                        "type": "function",
                    }
                ],
            )
            actual_decimals = await self._run(token.functions.decimals().call)
            if actual_decimals != token_decimals:
                raise ValueError("EVM token decimals do not match configuration")
            symbol_data = await self._run(
                self._w3.eth.call,
                {"to": contract, "data": "0x95d89b41"},
            )
            try:
                actual_symbol = decode_erc20_symbol(symbol_data)
            except ValueError as exc:
                raise ValueError("EVM token symbol metadata is invalid") from exc
            if actual_symbol.casefold() != route.symbol.casefold():
                raise ValueError("EVM token symbol does not match configuration")
        else:
            route = asset_route_for(
                self.rpc_network_key,
                self.native_symbol,
                self.settings,
            )
            if (
                not asset_route_matches(
                    route,
                    kind=AssetKind.NATIVE,
                    contract_address=None,
                    decimals=token_decimals,
                )
            ):
                raise ValueError(
                    "EVM Mainnet native asset is not production-ready"
                )

        value_base_units = value.scaleb(token_decimals)
        if value_base_units != value_base_units.to_integral_value():
            raise ValueError("Withdrawal amount exceeds the configured asset precision")
        amount = int(value_base_units)

        await self.verify_network_identity()
        fee = await self.estimate_fee(
            from_address=sender,
            to_address=recipient,
            value=value,
            token_contract=contract,
            token_decimals=token_decimals,
        )
        if (
            fee.gas_limit <= 0
            or fee.max_fee_per_gas_wei <= 0
            or fee.max_priority_fee_per_gas_wei < 0
            or fee.max_priority_fee_per_gas_wei > fee.max_fee_per_gas_wei
            or not fee.estimated_fee_native.is_finite()
            or fee.estimated_fee_native > maximum_fee_native
        ):
            raise ValueError("EVM Mainnet network fee exceeds the approved limit")

        nonce = await self._run(
            self._w3.eth.get_transaction_count,
            sender,
            "pending",
        )
        if isinstance(nonce, bool) or not isinstance(nonce, int) or nonce < 0:
            raise RuntimeError("EVM Mainnet RPC returned an invalid nonce")

        native_balance = await self.get_balance(sender)
        if contract is None:
            if native_balance < value + fee.estimated_fee_native:
                raise ValueError(
                    f"Insufficient {self.native_symbol} balance for amount and network fee"
                )
            tx: dict[str, Any] = {
                "from": sender,
                "to": recipient,
                "value": amount,
                "nonce": nonce,
                "chainId": self.chain_id,
                "gas": fee.gas_limit,
                **self._transaction_fee_fields(fee),
            }
        else:
            token_balance = await self.get_token_balance(
                sender,
                contract,
                token_decimals,
            )
            if token_balance < value:
                raise ValueError("Insufficient token balance")
            if native_balance < fee.estimated_fee_native:
                raise ValueError(f"Insufficient {self.native_symbol} balance for gas")
            token_contract_obj = self._w3.eth.contract(
                address=contract,
                abi=[
                    {
                        "inputs": [
                            {"name": "to", "type": "address"},
                            {"name": "value", "type": "uint256"},
                        ],
                        "name": "transfer",
                        "outputs": [{"name": "", "type": "bool"}],
                        "stateMutability": "nonpayable",
                        "type": "function",
                    }
                ],
            )
            tx = token_contract_obj.functions.transfer(
                recipient,
                amount,
            ).build_transaction(
                {
                    "from": sender,
                    "nonce": nonce,
                    "chainId": self.chain_id,
                    "gas": fee.gas_limit,
                    **self._transaction_fee_fields(fee),
                }
            )

        signed = await self.signing_provider.sign_transaction(
            operation_id=operation_id,
            sender=sender,
            transaction=tx,
        )
        raw_transaction = signed.raw_transaction
        self._validate_signed_transaction(
            raw_transaction,
            expected_transaction=tx,
            expected_sender=sender,
        )
        signed_hash = Web3.to_hex(Web3.keccak(raw_transaction))
        if (
            not _HASH32.fullmatch(signed_hash)
            or Account.recover_transaction(raw_transaction).lower() != sender.lower()
        ):
            raise RuntimeError("Signed EVM transaction failed identity validation")

        await self.verify_network_identity()
        await on_signed(signed_hash, nonce, signed.signer_id)
        broadcast_start_block = await self._run(lambda: self._w3.eth.block_number)
        if (
            isinstance(broadcast_start_block, bool)
            or not isinstance(broadcast_start_block, int)
            or broadcast_start_block < 0
        ):
            raise RuntimeError("EVM Mainnet RPC returned an invalid block number")
        await on_broadcast_attempt(broadcast_start_block)
        broadcast_hash = await self._broadcast_once(raw_transaction)
        if broadcast_hash.lower() != signed_hash.lower():
            raise RuntimeError("EVM Mainnet broadcast hash did not match signature")
        return BroadcastResult(tx_hash=signed_hash)

    @staticmethod
    def _decode_integer(value: object) -> int:
        if not isinstance(value, bytes):
            raise ValueError("Signed transaction has an invalid integer field")
        return int.from_bytes(value, "big")

    @classmethod
    def _validate_signed_transaction(
        cls,
        raw_transaction: bytes,
        *,
        expected_transaction: dict[str, Any],
        expected_sender: str,
    ) -> None:
        try:
            if not raw_transaction:
                raise ValueError("Signed transaction is empty")
            if raw_transaction[0] == 2:
                fields = rlp.decode(raw_transaction[1:])
                if not isinstance(fields, list) or len(fields) != 12:
                    raise ValueError("Signed EIP-1559 transaction has invalid fields")
                (
                    chain_id_bytes,
                    nonce_bytes,
                    priority_fee_bytes,
                    max_fee_bytes,
                    gas_bytes,
                    to_bytes,
                    value_bytes,
                    data_bytes,
                    access_list,
                    _parity_bytes,
                    _r_bytes,
                    _s_bytes,
                ) = fields
                if access_list != []:
                    raise ValueError("Signed transaction has an unexpected access list")
                chain_id = cls._decode_integer(chain_id_bytes)
                nonce = cls._decode_integer(nonce_bytes)
                gas = cls._decode_integer(gas_bytes)
                value = cls._decode_integer(value_bytes)
                fee_values = {
                    "maxPriorityFeePerGas": cls._decode_integer(priority_fee_bytes),
                    "maxFeePerGas": cls._decode_integer(max_fee_bytes),
                }
            else:
                fields = rlp.decode(raw_transaction)
                if not isinstance(fields, list) or len(fields) != 9:
                    raise ValueError("Signed legacy transaction has invalid fields")
                (
                    nonce_bytes,
                    gas_price_bytes,
                    gas_bytes,
                    to_bytes,
                    value_bytes,
                    data_bytes,
                    v_bytes,
                    _r_bytes,
                    _s_bytes,
                ) = fields
                nonce = cls._decode_integer(nonce_bytes)
                gas = cls._decode_integer(gas_bytes)
                value = cls._decode_integer(value_bytes)
                v = cls._decode_integer(v_bytes)
                if v < 35:
                    raise ValueError("Legacy transaction is not protected by a chain ID")
                chain_id = (v - 35) // 2
                fee_values = {"gasPrice": cls._decode_integer(gas_price_bytes)}
            expected_to = Web3.to_bytes(
                hexstr=Web3.to_checksum_address(str(expected_transaction["to"]))
            )
            expected_data_value = expected_transaction.get("data", b"")
            expected_data = (
                bytes.fromhex(expected_data_value[2:])
                if isinstance(expected_data_value, str)
                and expected_data_value.startswith("0x")
                else bytes(expected_data_value)
            )
            if (
                chain_id != expected_transaction.get("chainId")
                or nonce != expected_transaction.get("nonce")
                or gas != expected_transaction.get("gas")
                or to_bytes != expected_to
                or value != expected_transaction.get("value", 0)
                or data_bytes != expected_data
                or any(
                    fee_values.get(name) != expected_transaction.get(name)
                    for name in fee_values
                )
                or Account.recover_transaction(raw_transaction).lower()
                != expected_sender.lower()
            ):
                raise ValueError(
                    "Signed transaction differs from the approved transaction parameters"
                )
        except (rlp.DecodingError, TypeError, ValueError, KeyError) as exc:
            raise ValueError(
                "External EVM signer returned a transaction that failed validation"
            ) from exc

    async def _broadcast_once(self, raw_transaction: bytes) -> str:
        request_id = next(_BROADCAST_IDS)
        body = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "eth_sendRawTransaction",
            "params": [Web3.to_hex(raw_transaction)],
        }
        try:
            async with httpx.AsyncClient(
                timeout=self.settings.mainnet_rpc_timeout_seconds,
                follow_redirects=False,
            ) as client:
                response = await client.post(self.rpc_url, json=body)
            if not response.is_success:
                raise RuntimeError
            result = response.json()
        except (httpx.RequestError, RuntimeError, ValueError):
            raise RuntimeError(
                "EVM Mainnet broadcast outcome is uncertain; reconcile by hash"
            ) from None
        if (
            not isinstance(result, dict)
            or result.get("jsonrpc") != "2.0"
            or result.get("id") != request_id
            or result.get("error") is not None
        ):
            raise RuntimeError(
                "EVM Mainnet broadcast outcome is uncertain; reconcile by hash"
            )
        tx_hash = result.get("result")
        if not isinstance(tx_hash, str) or not _HASH32.fullmatch(tx_hash):
            raise RuntimeError(
                "EVM Mainnet broadcast outcome is uncertain; reconcile by hash"
            )
        return tx_hash
