"""Native TRX adapter for the explicitly configured Shasta testnet."""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

from google.protobuf.message import DecodeError
from tronpy import Tron, proto
from tronpy.abi import trx_abi
from tronpy.exceptions import AddressNotFound, TransactionNotFound
from tronpy.keys import PrivateKey, to_raw_address
from tronpy.providers import HTTPProvider

from app.blockchain.adapters.base import BroadcastResult, FeeEstimate, TxInfo
from app.core import financial_execution
from app.core.config import Settings
from app.core.rpc_policy import assert_testnet_rpc_endpoint
from app.services.tron_wallet import validate_tron_address

SUN_PER_TRX = 1_000_000
TRANSACTION_RESULT_BANDWIDTH_ALLOWANCE = 64
_TXID_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_RESOURCE_FIELDS = (
    "freeNetLimit",
    "freeNetUsed",
    "NetLimit",
    "NetUsed",
    "EnergyLimit",
    "EnergyUsed",
)
_RESOURCE_CONTEXT_FIELDS = (
    "TotalNetLimit",
    "TotalNetWeight",
    "TotalEnergyLimit",
    "TotalEnergyWeight",
    "tronPowerLimit",
    "tronPowerUsed",
)
_RESOURCE_ARRAY_FIELDS = ("assetNetLimit", "assetNetUsed")

ClientFactory = Callable[[], AbstractAsyncContextManager[Any]]


class TronAdapter:
    network_key = "tron_shasta"
    chain_id = None
    native_symbol = "TRX"

    def __init__(
        self,
        rpc_url: str,
        *,
        max_fee_sun: int,
        client_factory: ClientFactory | None = None,
    ) -> None:
        parsed = urlsplit(rpc_url)
        if (
            parsed.scheme.lower() != "https"
            or parsed.hostname != "api.shasta.trongrid.io"
            or parsed.port is not None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("TRON adapter requires the official Shasta HTTPS endpoint")
        assert_testnet_rpc_endpoint("tron_shasta", rpc_url)
        if isinstance(max_fee_sun, bool) or not 1 <= max_fee_sun <= 100_000_000:
            raise ValueError("TRON maximum fee must be between 1 and 100000000 Sun")
        self.rpc_url = rpc_url.rstrip("/")
        self.max_fee_sun = max_fee_sun
        self._client_factory = client_factory or self._new_client

    def _new_client(self) -> AbstractAsyncContextManager[Any]:
        assert_testnet_rpc_endpoint("tron_shasta", self.rpc_url)
        provider = HTTPProvider(endpoint_uri=self.rpc_url, timeout=30)
        return Tron(provider=provider, network="shasta")

    def _rpc_client(self) -> AbstractAsyncContextManager[Any]:
        assert_testnet_rpc_endpoint("tron_shasta", self.rpc_url)
        return self._client_factory()

    @staticmethod
    async def _client_call(
        function: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if inspect.iscoroutinefunction(function):
            return await function(*args, **kwargs)
        result = await asyncio.to_thread(function, *args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

    def validate_address(self, address: str) -> str:
        return validate_tron_address(address)

    @staticmethod
    def _to_sun(value: Decimal) -> int:
        if not value.is_finite() or value <= 0:
            raise ValueError("TRX amount must be positive and finite")
        sun = value * SUN_PER_TRX
        if sun != sun.to_integral_value():
            raise ValueError("TRX amount cannot have more than 6 decimal places")
        raw = int(sun)
        if raw > (2**63 - 1):
            raise ValueError("TRX amount is out of range")
        return raw

    @staticmethod
    def _resource_integer(value: Any, name: str) -> int:
        if not isinstance(value, (int, str)):
            raise RuntimeError(f"TRON account resource field {name} is invalid")
        if isinstance(value, bool):
            raise RuntimeError(f"TRON account resource field {name} is invalid")
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            raise RuntimeError(f"TRON account resource field {name} is invalid") from None
        if parsed < 0:
            raise RuntimeError(f"TRON account resource field {name} is invalid")
        return parsed

    @classmethod
    def _account_resources(cls, resource: Any) -> dict[str, int]:
        recognized_fields = (
            *_RESOURCE_FIELDS,
            *_RESOURCE_CONTEXT_FIELDS,
            *_RESOURCE_ARRAY_FIELDS,
        )
        if (
            not isinstance(resource, Mapping)
            or not resource
            or "Error" in resource
            or not any(name in resource for name in recognized_fields)
        ):
            raise RuntimeError("TRON account resource data is unavailable")
        for name in (*_RESOURCE_FIELDS, *_RESOURCE_CONTEXT_FIELDS):
            if name in resource:
                cls._resource_integer(resource[name], name)
        for name in _RESOURCE_ARRAY_FIELDS:
            if name in resource and not isinstance(resource[name], list):
                raise RuntimeError(f"TRON account resource field {name} is invalid")
        return {
            name: cls._resource_integer(resource.get(name, 0), name)
            for name in _RESOURCE_FIELDS
        }

    @staticmethod
    def _chain_parameter_sun(parameters: Any, key: str) -> int:
        entries = (
            parameters.get("chainParameter")
            if isinstance(parameters, Mapping)
            else parameters
        )
        if not isinstance(entries, list):
            raise RuntimeError("TRON chain fee parameters are unavailable")
        for item in entries:
            if isinstance(item, Mapping) and item.get("key") == key:
                value = item.get("value")
                if isinstance(value, bool) or not isinstance(value, (int, str)):
                    break
                try:
                    parsed = int(value)
                except (TypeError, ValueError):
                    break
                if parsed >= 0:
                    return parsed
                break
        raise RuntimeError(f"TRON chain parameter {key} is unavailable")

    @staticmethod
    def _transaction_fee_sun(parameters: Any) -> int:
        try:
            fee = TronAdapter._chain_parameter_sun(
                parameters,
                "getTransactionFee",
            )
        except RuntimeError:
            raise RuntimeError(
                "TRON transaction bandwidth fee is unavailable"
            ) from None
        if fee == 0:
            raise RuntimeError("TRON transaction bandwidth fee is unavailable")
        return fee

    @staticmethod
    def _serialized_native_transfer_bandwidth(transaction: Any) -> int:
        raw_data_hex = getattr(transaction, "raw_data_hex", None)
        if not isinstance(raw_data_hex, str) or not raw_data_hex:
            raise RuntimeError("TRON unsigned transaction data is unavailable")
        try:
            raw_data = bytes.fromhex(raw_data_hex)
            wire_transaction = proto.tron_pb2.Transaction()
            wire_transaction.raw_data.ParseFromString(raw_data)
            wire_transaction.signature.append(bytes(65))
        except (ValueError, TypeError, DecodeError):
            raise RuntimeError("TRON unsigned transaction data is invalid") from None
        if not wire_transaction.raw_data.contract:
            raise RuntimeError("TRON unsigned transaction has no contract")
        return (
            wire_transaction.ByteSize()
            + TRANSACTION_RESULT_BANDWIDTH_ALLOWANCE
        )

    async def get_balance(self, address: str) -> Decimal:
        owner = self.validate_address(address)
        async with self._rpc_client() as client:
            balance = await self._client_call(client.get_account_balance, owner)
        try:
            amount = Decimal(str(balance))
        except (InvalidOperation, TypeError, ValueError):
            raise RuntimeError("TRON balance response is invalid") from None
        if not amount.is_finite() or amount < 0:
            raise RuntimeError("TRON balance response is invalid")
        return amount

    async def get_token_balance(self, address: str, contract: str, decimals: int) -> Decimal:
        owner = self.validate_address(address)
        contract_address = self.validate_address(contract)
        if type(decimals) is not int or decimals != 6:
            raise ValueError("Shasta USDT must use six decimals")
        owner_raw = to_raw_address(owner)
        parameter = owner_raw[1:].hex().rjust(64, "0")
        async with self._rpc_client() as client:
            response = await self._client_call(
                client.trigger_constant_contract,
                owner,
                contract_address,
                "balanceOf(address)",
                parameter,
            )
        if not isinstance(response, Mapping):
            raise RuntimeError("TRON TRC-20 balance response is invalid")
        result = response.get("constant_result")
        if not isinstance(result, list) or len(result) != 1:
            raise RuntimeError("TRON TRC-20 balance response is invalid")
        raw = result[0]
        if not isinstance(raw, str) or not re.fullmatch(r"^[0-9a-fA-F]{64}$", raw):
            raise RuntimeError("TRON TRC-20 balance response is invalid")
        base_units = int(raw, 16)
        if base_units < 0 or base_units > (2**256 - 1):
            raise RuntimeError("TRON TRC-20 balance response is invalid")
        return Decimal(base_units).scaleb(-decimals)

    async def estimate_fee(
        self,
        *,
        from_address: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 6,
    ) -> FeeEstimate:
        if token_contract is not None:
            contract_address = self.validate_address(token_contract)
            owner = self.validate_address(from_address)
            recipient = self.validate_address(to_address)
            if type(token_decimals) is not int or token_decimals != 6:
                raise ValueError("Shasta USDT must use six decimals")
            scaled = value.scaleb(token_decimals)
            if scaled != scaled.to_integral_value():
                raise ValueError("TRC-20 amount exceeds six decimal places")
            amount_base_units = int(scaled)
            if amount_base_units <= 0 or amount_base_units >= 1 << 256:
                raise ValueError("TRC-20 amount must be a positive uint256")
            owner_raw = to_raw_address(owner)
            recipient_raw = to_raw_address(recipient)
            parameter = (
                recipient_raw[1:].hex().rjust(64, "0")
                + amount_base_units.to_bytes(32, "big").hex()
            )
            async with self._rpc_client() as client:
                resources = self._account_resources(
                    await self._client_call(client.get_account_resource, owner)
                )
                simulation = await self._client_call(
                    client.trigger_constant_contract,
                    owner,
                    contract_address,
                    "transfer(address,uint256)",
                    parameter,
                )
                parameters = await self._client_call(client.get_chain_parameters)
            if not isinstance(simulation, Mapping):
                raise RuntimeError("TRON TRC-20 fee simulation is invalid")
            energy_used_value = simulation.get("energy_used")
            if isinstance(energy_used_value, bool) or not isinstance(
                energy_used_value, (int, str)
            ):
                raise RuntimeError("TRON TRC-20 energy estimate is unavailable")
            try:
                energy_required = int(energy_used_value)
            except (TypeError, ValueError):
                raise RuntimeError("TRON TRC-20 energy estimate is unavailable") from None
            if energy_required < 0:
                raise RuntimeError("TRON TRC-20 energy estimate is unavailable")
            energy_available = max(
                0, resources["EnergyLimit"] - resources["EnergyUsed"]
            )
            energy_fee = self._chain_parameter_sun(parameters, "getEnergyFee")
            energy_shortfall = max(0, energy_required - energy_available)
            energy_fee_sun = energy_shortfall * energy_fee
            bandwidth_required = 268
            free_bandwidth = max(
                0, resources["freeNetLimit"] - resources["freeNetUsed"]
            )
            staked_bandwidth = max(
                0, resources["NetLimit"] - resources["NetUsed"]
            )
            bandwidth_fee = self._chain_parameter_sun(parameters, "getTransactionFee")
            bandwidth_fee_sun = (
                0
                if max(free_bandwidth, staked_bandwidth) >= bandwidth_required
                else bandwidth_required * bandwidth_fee
            )
            total_fee_sun = energy_fee_sun + bandwidth_fee_sun
            if total_fee_sun > self.max_fee_sun:
                raise ValueError("Estimated TRON fee exceeds the configured maximum")
            return FeeEstimate(
                gas_limit=energy_required,
                max_fee_per_gas_wei=0,
                max_priority_fee_per_gas_wei=0,
                estimated_fee_native=Decimal(total_fee_sun) / SUN_PER_TRX,
                native_symbol=self.native_symbol,
                estimated_fee_sun=total_fee_sun,
                bandwidth_required=bandwidth_required,
                bandwidth_available=max(free_bandwidth, staked_bandwidth),
                energy_required=energy_required,
                energy_available=energy_available,
            )
        if token_contract is not None or token_decimals != 6:
            raise ValueError("Only native TRX is supported on Shasta")
        self._to_sun(value)
        owner = self.validate_address(from_address)
        recipient = self.validate_address(to_address)
        async with self._rpc_client() as client:
            resources = self._account_resources(
                await self._client_call(client.get_account_resource, owner)
            )
            ref_block_id = await self._client_call(client.get_latest_solid_block_id)
            if not isinstance(ref_block_id, str) or not re.fullmatch(
                r"[0-9a-fA-F]{64}", ref_block_id
            ):
                raise RuntimeError("TRON Shasta returned an invalid solid block ID")
            builder = await self._client_call(
                client.trx.transfer,
                owner,
                recipient,
                self._to_sun(value),
            )
            transaction = await self._client_call(
                builder.build,
                offline=True,
                ref_block_id=ref_block_id,
            )
            bandwidth_required = self._serialized_native_transfer_bandwidth(
                transaction
            )
            parameters = await self._client_call(client.get_chain_parameters)
            fee_per_bandwidth = self._transaction_fee_sun(parameters)
            try:
                recipient_account = await self._client_call(client.get_account, recipient)
            except AddressNotFound:
                recipient_is_active = False
            else:
                if not isinstance(recipient_account, Mapping) or not recipient_account:
                    raise RuntimeError("TRON recipient account response is invalid")
                if recipient_account.get("address") != recipient:
                    raise RuntimeError("TRON recipient account response is mismatched")
                recipient_is_active = True

        free_bandwidth = max(
            0, resources["freeNetLimit"] - resources["freeNetUsed"]
        )
        staked_bandwidth = max(0, resources["NetLimit"] - resources["NetUsed"])
        bandwidth_burn = 0
        account_creation_fee = 0
        if recipient_is_active:
            if staked_bandwidth < bandwidth_required:
                # The shared network free-bandwidth pool is not exposed by this RPC.
                # Charge the full burn as a conservative upper-bound estimate.
                bandwidth_burn = bandwidth_required * fee_per_bandwidth
        else:
            activation_fee = self._chain_parameter_sun(
                parameters,
                "getCreateNewAccountFeeInSystemContract",
            )
            create_account_fee = self._chain_parameter_sun(
                parameters,
                "getCreateAccountFee",
            )
            bandwidth_rate = self._chain_parameter_sun(
                parameters,
                "getCreateNewAccountBandwidthRate",
            )
            account_creation_fee = activation_fee
            if staked_bandwidth < bandwidth_required * bandwidth_rate:
                account_creation_fee += create_account_fee

        total_fee_sun = bandwidth_burn + account_creation_fee
        if total_fee_sun > self.max_fee_sun:
            raise ValueError("Estimated TRON fee exceeds the configured maximum")

        return FeeEstimate(
            gas_limit=0,
            max_fee_per_gas_wei=0,
            max_priority_fee_per_gas_wei=0,
            estimated_fee_native=Decimal(total_fee_sun) / SUN_PER_TRX,
            native_symbol=self.native_symbol,
            estimated_fee_sun=total_fee_sun,
            bandwidth_required=bandwidth_required,
            bandwidth_available=(
                max(free_bandwidth, staked_bandwidth)
                if recipient_is_active
                else staked_bandwidth
            ),
            energy_required=0,
            energy_available=max(
                0, resources["EnergyLimit"] - resources["EnergyUsed"]
            ),
        )

    async def send_transaction(
        self,
        *,
        private_key: str,
        from_address: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 6,
        maximum_fee_native: Decimal | None = None,
        on_signed: Callable[[str, int | None], Awaitable[None]] | None = None,
        execution_settings: Settings | None = None,
    ) -> BroadcastResult:
        if execution_settings is None:
            financial_execution.assert_financial_execution_allowed("TRON broadcast")
        financial_execution.assert_testnet_execution_allowed(
            execution_settings,
            network_key=self.network_key,
            network_is_testnet=True,
            chain_id=None,
        )
        if (
            execution_settings.rpc_for(self.network_key).rstrip("/")
            != self.rpc_url.rstrip("/")
        ):
            raise financial_execution.FinancialExecutionDisabledError(
                "TRON adapter RPC does not match the explicitly configured testnet"
            )
        if on_signed is None:
            raise RuntimeError(
                "TRON broadcast requires durable transaction identity persistence"
            )
        if token_contract is not None:
            contract_address = self.validate_address(token_contract)
            if type(token_decimals) is not int or token_decimals != 6:
                raise ValueError("Shasta USDT must use six decimals")
            owner = self.validate_address(from_address)
            recipient = self.validate_address(to_address)
            scaled = value.scaleb(token_decimals)
            if scaled != scaled.to_integral_value():
                raise ValueError("TRC-20 amount exceeds six decimal places")
            amount_base_units = int(scaled)
            if amount_base_units <= 0 or amount_base_units >= 1 << 256:
                raise ValueError("TRC-20 amount must be a positive uint256")
            if maximum_fee_native is not None:
                estimate = await self.estimate_fee(
                    from_address=owner,
                    to_address=recipient,
                    value=value,
                    token_contract=contract_address,
                    token_decimals=token_decimals,
                )
                if estimate.estimated_fee_native > maximum_fee_native:
                    raise ValueError("Current TRON fee exceeds the approved quote maximum")
            try:
                key_bytes = bytes.fromhex(private_key.removeprefix("0x"))
                signing_key = PrivateKey(key_bytes)
            except (TypeError, ValueError):
                raise ValueError("Invalid TRON signing key") from None
            if len(key_bytes) != 32:
                raise ValueError("Invalid TRON signing key")
            if signing_key.public_key.to_base58check_address() != owner:
                raise ValueError("TRON signing key does not match the source address")
            async with self._rpc_client() as client:
                ref_block_id = await self._client_call(
                    client.get_latest_solid_block_id
                )
                if not isinstance(ref_block_id, str) or not re.fullmatch(
                    r"[0-9a-fA-F]{64}",
                    ref_block_id,
                ):
                    raise RuntimeError("TRON Shasta returned an invalid solid block ID")
                contract = await self._client_call(
                    client.get_contract,
                    contract_address,
                )
                method = contract.functions.transfer.with_owner(owner)
                builder = await self._client_call(
                    method,
                    recipient,
                    amount_base_units,
                )
                builder = builder.fee_limit(self.max_fee_sun)
                transaction = await self._client_call(
                    builder.build,
                    offline=True,
                    ref_block_id=ref_block_id,
                )
                signed = transaction.sign(signing_key)
                signed_txid = str(signed.txid).lower()
                if not _TXID_PATTERN.fullmatch(signed_txid):
                    raise RuntimeError("TRON transaction returned an invalid local ID")
                signed_json = signed.to_json()
                raw_data = (
                    signed_json.get("raw_data")
                    if isinstance(signed_json, Mapping)
                    else None
                )
                expiration_ms = (
                    raw_data.get("expiration")
                    if isinstance(raw_data, Mapping)
                    else None
                )
                if (
                    isinstance(expiration_ms, bool)
                    or not isinstance(expiration_ms, int)
                    or expiration_ms <= 0
                ):
                    raise RuntimeError(
                        "TRON signed transaction expiration is unavailable"
                    )
                await on_signed(signed_txid, expiration_ms)
                response = await self._client_call(client.broadcast, signed)
            if not isinstance(response, Mapping) or response.get("result") is not True:
                raise RuntimeError("TRON node did not accept the signed transaction")
            broadcast_txid = response.get("txid")
            if (
                not isinstance(broadcast_txid, str)
                or broadcast_txid.lower() != signed_txid
            ):
                raise RuntimeError(
                    "TRON broadcast transaction ID did not match the local ID"
                )
            return BroadcastResult(tx_hash=signed_txid)
        if token_contract is not None or token_decimals != 6:
            raise ValueError("Only native TRX is supported on Shasta")
        if maximum_fee_native is not None:
            if not maximum_fee_native.is_finite() or maximum_fee_native < 0:
                raise ValueError("TRON maximum fee must be finite and nonnegative")
            estimate = await self.estimate_fee(
                from_address=from_address,
                to_address=to_address,
                value=value,
                token_contract=token_contract,
                token_decimals=token_decimals,
            )
            if estimate.estimated_fee_native > maximum_fee_native:
                raise ValueError("Current TRON fee exceeds the approved quote maximum")
        amount_sun = self._to_sun(value)
        owner = self.validate_address(from_address)
        recipient = self.validate_address(to_address)
        try:
            key_bytes = bytes.fromhex(private_key.removeprefix("0x"))
            signing_key = PrivateKey(key_bytes)
        except (TypeError, ValueError):
            raise ValueError("Invalid TRON signing key") from None
        if len(key_bytes) != 32:
            raise ValueError("Invalid TRON signing key")
        if signing_key.public_key.to_base58check_address() != owner:
            raise ValueError("TRON signing key does not match the source address")

        async with self._rpc_client() as client:
            ref_block_id = await self._client_call(client.get_latest_solid_block_id)
            if not isinstance(ref_block_id, str) or not re.fullmatch(
                r"[0-9a-fA-F]{64}", ref_block_id
            ):
                raise RuntimeError("TRON Shasta returned an invalid solid block ID")
            builder = await self._client_call(
                client.trx.transfer,
                owner,
                recipient,
                amount_sun,
            )
            transaction = await self._client_call(
                builder.build,
                offline=True,
                ref_block_id=ref_block_id,
            )
            signed = transaction.sign(signing_key)
            signed_txid = str(signed.txid).lower()
            if not _TXID_PATTERN.fullmatch(signed_txid):
                raise RuntimeError("TRON transaction returned an invalid local ID")
            signed_json = signed.to_json()
            raw_data = signed_json.get("raw_data") if isinstance(signed_json, Mapping) else None
            expiration_ms = raw_data.get("expiration") if isinstance(raw_data, Mapping) else None
            if (
                isinstance(expiration_ms, bool)
                or not isinstance(expiration_ms, int)
                or expiration_ms <= 0
            ):
                raise RuntimeError("TRON signed transaction expiration is unavailable")
            await on_signed(signed_txid, expiration_ms)
            response = await self._client_call(client.broadcast, signed)

        if not isinstance(response, Mapping) or response.get("result") is not True:
            raise RuntimeError("TRON node did not accept the signed transaction")
        broadcast_txid = response.get("txid")
        if not isinstance(broadcast_txid, str) or broadcast_txid.lower() != signed_txid:
            raise RuntimeError("TRON broadcast transaction ID did not match the local ID")
        return BroadcastResult(tx_hash=signed_txid)

    @staticmethod
    def _transaction_info(
        tx_hash: str,
        transaction: Any,
        info: Any,
        solid_height: int,
    ) -> TxInfo:
        if not isinstance(transaction, Mapping):
            raise RuntimeError("TRON transaction response is invalid")
        returned_txid = transaction.get("txID")
        if not isinstance(returned_txid, str) or returned_txid.lower() != tx_hash:
            raise RuntimeError("TRON transaction lookup returned a mismatched ID")
        if not isinstance(info, Mapping):
            raise RuntimeError("TRON transaction receipt is invalid")
        returned_info_id = info.get("id")
        if returned_info_id is not None and (
            not isinstance(returned_info_id, str)
            or returned_info_id.lower() != tx_hash
        ):
            raise RuntimeError("TRON transaction receipt returned a mismatched ID")
        block_number_value = info.get("blockNumber")
        block_number = int(block_number_value) if block_number_value is not None else None
        receipt = info.get("receipt") or {}
        ret = transaction.get("ret") or []
        if not isinstance(ret, list):
            raise RuntimeError("TRON transaction response is invalid")
        contract_result = (
            ret[0].get("contractRet")
            if ret and isinstance(ret[0], Mapping)
            else None
        )
        result = receipt.get("result") if isinstance(receipt, Mapping) else None
        result = result or contract_result
        if result == "SUCCESS":
            status = "success"
        elif result and result != "SUCCESS":
            status = "failed"
        else:
            status = "pending"
        confirmations = (
            max(0, solid_height - block_number + 1)
            if block_number is not None
            else 0
        )
        block_id = info.get("blockID")
        return TxInfo(
            tx_hash=tx_hash,
            status=status,
            block_number=block_number,
            confirmations=confirmations,
            from_address=None,
            to_address=None,
            value_wei=0,
            block_hash=block_id.lower()
            if isinstance(block_id, str)
            and _TXID_PATTERN.fullmatch(block_id.lower())
            else None,
        )

    @staticmethod
    def _pending_transaction_info(tx_hash: str) -> TxInfo:
        return TxInfo(
            tx_hash=tx_hash,
            status="pending",
            block_number=None,
            confirmations=0,
            from_address=None,
            to_address=None,
            value_wei=0,
        )

    async def get_transaction(self, tx_hash: str) -> TxInfo:
        normalized = tx_hash.removeprefix("0x").lower()
        if not _TXID_PATTERN.fullmatch(normalized):
            raise ValueError("Invalid TRON transaction ID")
        async with self._rpc_client() as client:
            try:
                transaction = await self._client_call(client.get_transaction, normalized)
            except TransactionNotFound:
                transaction = None
            if not transaction:
                return self._pending_transaction_info(normalized)
            try:
                info = await self._client_call(client.get_transaction_info, normalized)
            except TransactionNotFound:
                info = None
            if not info:
                return self._pending_transaction_info(normalized)
            block_number_value = info.get("blockNumber") if isinstance(info, Mapping) else None
            solid_height = (
                await self._client_call(client.get_latest_solid_block_number)
                if block_number_value is not None
                else 0
            )
        return self._transaction_info(normalized, transaction, info, int(solid_height))

    async def get_transaction_status(self, tx_hash: str) -> str:
        status = (await self.get_transaction(tx_hash)).status
        return "failed" if status == "expired" else status

    async def reconcile_transaction(
        self,
        tx_hash: str,
        expiration_ms: int,
    ) -> TxInfo:
        normalized = tx_hash.removeprefix("0x").lower()
        if not _TXID_PATTERN.fullmatch(normalized):
            raise ValueError("Invalid TRON transaction ID")
        if (
            isinstance(expiration_ms, bool)
            or not isinstance(expiration_ms, int)
            or expiration_ms <= 0
        ):
            raise ValueError("Invalid TRON transaction expiration")

        info = await self.get_transaction(normalized)
        if info.status != "pending" or info.block_number is not None:
            return info

        async with self._rpc_client() as client:
            try:
                solid_transaction = await self._client_call(
                    client.get_solid_transaction,
                    normalized,
                )
            except TransactionNotFound:
                solid_block = await self._client_call(client.get_latest_solid_block)
                header = (
                    solid_block.get("block_header")
                    if isinstance(solid_block, Mapping)
                    else None
                )
                raw_data = header.get("raw_data") if isinstance(header, Mapping) else None
                solid_timestamp = (
                    raw_data.get("timestamp") if isinstance(raw_data, Mapping) else None
                )
                if (
                    isinstance(solid_timestamp, bool)
                    or not isinstance(solid_timestamp, int)
                    or solid_timestamp < 0
                ):
                    raise RuntimeError(
                        "TRON solid block timestamp is unavailable"
                    ) from None
                if solid_timestamp > expiration_ms:
                    return TxInfo(
                        tx_hash=normalized,
                        status="expired",
                        block_number=None,
                        confirmations=0,
                        from_address=None,
                        to_address=None,
                        value_wei=0,
                    )
                return info
            try:
                solid_info = await self._client_call(
                    client.get_solid_transaction_info,
                    normalized,
                )
            except TransactionNotFound:
                return info
            solid_height = await self._client_call(client.get_latest_solid_block_number)
        return self._transaction_info(
            normalized,
            solid_transaction,
            solid_info,
            int(solid_height),
        )

    async def get_latest_block(self) -> int:
        async with self._rpc_client() as client:
            return int(await self._client_call(client.get_latest_block_number))

    async def get_block_hash(self, block_number: int) -> str:
        if type(block_number) is not int or block_number < 0:
            raise ValueError("Invalid TRON block number")
        async with self._rpc_client() as client:
            block = await self._client_call(
                client.get_block,
                block_number,
                visible=True,
            )
        if not isinstance(block, Mapping):
            raise RuntimeError("TRON block response is invalid")
        block_id = block.get("blockID")
        if not isinstance(block_id, str) or not _TXID_PATTERN.fullmatch(
            block_id.lower()
        ):
            raise RuntimeError("TRON block ID is invalid")
        return block_id.lower()

    async def get_native_incoming(
        self, address: str, from_block: int, to_block: int
    ) -> list[dict]:
        recipient = self.validate_address(address)
        if (
            type(from_block) is not int
            or type(to_block) is not int
            or from_block < 0
            or to_block < from_block
            or to_block - from_block >= 1000
        ):
            raise ValueError("Invalid TRON block range")

        transfers: list[dict] = []
        async with self._rpc_client() as client:
            for block_number in range(from_block, to_block + 1):
                block = await self._client_call(
                    client.get_block,
                    block_number,
                    visible=True,
                )
                if not isinstance(block, Mapping):
                    raise RuntimeError("TRON block response is invalid")
                block_id = block.get("blockID")
                if not isinstance(block_id, str) or not _TXID_PATTERN.fullmatch(
                    block_id.lower()
                ):
                    raise RuntimeError("TRON block ID is invalid")
                transactions = block.get("transactions", [])
                if not isinstance(transactions, list):
                    raise RuntimeError("TRON block transaction list is invalid")
                for transaction in transactions:
                    if not isinstance(transaction, Mapping):
                        raise RuntimeError("TRON block transaction is invalid")
                    tx_hash = transaction.get("txID")
                    if not isinstance(tx_hash, str) or not _TXID_PATTERN.fullmatch(
                        tx_hash.lower()
                    ):
                        raise RuntimeError("TRON block transaction ID is invalid")
                    raw_data = transaction.get("raw_data")
                    contracts = (
                        raw_data.get("contract")
                        if isinstance(raw_data, Mapping)
                        else None
                    )
                    if not isinstance(contracts, list):
                        raise RuntimeError("TRON transaction contracts are invalid")
                    results = transaction.get("ret", [])
                    if not isinstance(results, list):
                        raise RuntimeError("TRON transaction result is invalid")
                    for contract_index, contract in enumerate(contracts):
                        if not isinstance(contract, Mapping):
                            raise RuntimeError("TRON transaction contract is invalid")
                        if contract.get("type") != "TransferContract":
                            continue
                        parameter = contract.get("parameter")
                        value = (
                            parameter.get("value")
                            if isinstance(parameter, Mapping)
                            else None
                        )
                        if not isinstance(value, Mapping):
                            raise RuntimeError("TRON transfer contract data is invalid")
                        try:
                            transfer_recipient = self.validate_address(
                                value["to_address"]
                            )
                        except (KeyError, TypeError, ValueError):
                            raise RuntimeError(
                                "TRON transfer contract address is invalid"
                            ) from None
                        if transfer_recipient != recipient:
                            continue
                        if contract_index >= len(results):
                            raise RuntimeError(
                                "TRON transfer transaction result is unavailable"
                            )
                        result = results[contract_index]
                        if not isinstance(result, Mapping):
                            raise RuntimeError("TRON transaction result is invalid")
                        if result.get("contractRet") != "SUCCESS":
                            continue
                        try:
                            sender = self.validate_address(value["owner_address"])
                        except (KeyError, TypeError, ValueError):
                            raise RuntimeError(
                                "TRON transfer contract address is invalid"
                            ) from None
                        amount = value.get("amount")
                        if (
                            isinstance(amount, bool)
                            or not isinstance(amount, int)
                            or amount <= 0
                        ):
                            raise RuntimeError("TRON transfer amount is invalid")
                        transfers.append(
                            {
                                "tx_hash": tx_hash.lower(),
                                "block_number": block_number,
                                "block_hash": block_id.lower(),
                                "event_index": contract_index,
                                "from": sender,
                                "to": transfer_recipient,
                                "value_wei": amount,
                            }
                        )
        return transfers

    async def get_token_transfers(
        self, address: str, contract: str, from_block: int, to_block: int
    ) -> list[dict]:
        recipient = self.validate_address(address)
        contract_address = self.validate_address(contract)
        if (
            type(from_block) is not int
            or type(to_block) is not int
            or from_block < 0
            or to_block < from_block
            or to_block - from_block >= 1000
        ):
            raise ValueError("Invalid TRON block range")

        contract_raw = to_raw_address(contract_address).hex().lower()
        contract_raw_short = contract_raw.removeprefix("41")
        transfer_topic = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
        transfers: list[dict] = []
        async with self._rpc_client() as client:
            for block_number in range(from_block, to_block + 1):
                block = await self._client_call(client.get_block, block_number, visible=True)
                if not isinstance(block, Mapping):
                    raise RuntimeError("TRON block response is invalid")
                block_id = block.get("blockID")
                if not isinstance(block_id, str) or not _TXID_PATTERN.fullmatch(block_id.lower()):
                    raise RuntimeError("TRON block ID is invalid")
                transactions = block.get("transactions", [])
                if not isinstance(transactions, list):
                    raise RuntimeError("TRON block transaction list is invalid")
                for transaction in transactions:
                    if not isinstance(transaction, Mapping):
                        raise RuntimeError("TRON block transaction is invalid")
                    tx_hash = transaction.get("txID")
                    if not isinstance(tx_hash, str) or not _TXID_PATTERN.fullmatch(tx_hash.lower()):
                        raise RuntimeError("TRON block transaction ID is invalid")
                    info = await self._client_call(
                        client.get_transaction_info,
                        tx_hash.lower(),
                    )
                    if not isinstance(info, Mapping):
                        continue
                    logs = info.get("log", [])
                    if not isinstance(logs, list):
                        raise RuntimeError("TRON transaction log response is invalid")
                    for event_index, log in enumerate(logs):
                        if not isinstance(log, Mapping):
                            raise RuntimeError("TRON transaction log is invalid")
                        log_address = log.get("address")
                        if not isinstance(log_address, str):
                            continue
                        log_address_normalized = log_address.lower()
                        if log_address_normalized not in {
                            contract_raw,
                            contract_raw_short,
                        }:
                            continue
                        topics = log.get("topics")
                        if not isinstance(topics, list) or not topics:
                            continue
                        if str(topics[0]).lower() != transfer_topic:
                            continue
                        if len(topics) < 3:
                            continue
                        recipient_topic = str(topics[2]).lower()
                        recipient_raw = recipient_topic[-40:]
                        try:
                            from tronpy.keys import to_base58check_address

                            transfer_recipient = to_base58check_address(
                                bytes.fromhex("41" + recipient_raw)
                            )
                        except (TypeError, ValueError):
                            raise RuntimeError("TRON TRC-20 recipient topic is invalid") from None
                        if transfer_recipient != recipient:
                            continue
                        data = log.get("data")
                        if not isinstance(data, str) or not re.fullmatch(
                            r"^[0-9a-fA-F]{64}$",
                            data,
                        ):
                            raise RuntimeError("TRON TRC-20 transfer data is invalid")
                        value = int(data, 16)
                        if value <= 0:
                            continue
                        sender_topic = str(topics[1]).lower()
                        sender_raw = sender_topic[-40:]
                        try:
                            from tronpy.keys import to_base58check_address

                            sender = to_base58check_address(
                                bytes.fromhex("41" + sender_raw)
                            )
                        except (TypeError, ValueError):
                            raise RuntimeError("TRON TRC-20 sender topic is invalid") from None
                        transfers.append(
                            {
                                "tx_hash": tx_hash.lower(),
                                "block_number": block_number,
                                "block_hash": block_id.lower(),
                                "event_index": event_index,
                                "from": sender,
                                "to": transfer_recipient,
                                "value": value,
                                "contract_address": contract_address,
                            }
                        )
        return transfers
