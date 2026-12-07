from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Protocol

from tronpy.keys import to_base58check_address

from app.blockchain.adapters.tron_mainnet_readonly import (
    TronMainnetProviderPair,
    TronMainnetReadOnlyProvider,
    TronProviderError,
)
from app.core.config import Settings
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.services.tron_wallet import validate_tron_address
from app.services.tron_withdrawal import (
    TronNativeCall,
    TronResourceSnapshot,
    TronTransferCall,
    validate_unsigned_tron_transfer,
)


class TronResourceProviderError(RuntimeError):
    """TRON resource data is missing, stale, malformed, or conflicting."""


class ReadOnlyTronResourceProvider(Protocol):
    async def snapshot_for_transfer(
        self,
        *,
        call: TronTransferCall,
        sender_address: str,
        maximum_fee_sun: int,
    ) -> TronResourceSnapshot: ...


class TronMainnetTrc20ResourceProvider:
    """Read-only resource query using two independent configured TRON providers."""

    def __init__(self, providers: TronMainnetProviderPair) -> None:
        self.providers = providers

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        primary_transport=None,
        secondary_transport=None,
    ) -> TronMainnetTrc20ResourceProvider:
        return cls(
            TronMainnetProviderPair.from_settings(
                settings,
                primary_transport=primary_transport,
                secondary_transport=secondary_transport,
            )
        )

    async def snapshot_for_transfer(
        self,
        *,
        call: TronTransferCall,
        sender_address: str,
        maximum_fee_sun: int,
    ) -> TronResourceSnapshot:
        native_transfer = isinstance(call, TronNativeCall)
        if (
            call.network_key != TRON_MAINNET_NETWORK_KEY
            or (
                native_transfer
                and call.contract_address != TRON_MAINNET_NATIVE_CONTRACT_MARKER
            )
            or (
                not native_transfer
                and (
                    call.contract_address != TRON_MAINNET_USDT_CONTRACT
                    or len(call.calldata) != 136
                    or call.calldata[:8] != "a9059cbb"
                )
            )
            or type(maximum_fee_sun) is not int
            or maximum_fee_sun <= 0
        ):
            raise TronResourceProviderError(
                "Resource request is not an approved TRON Mainnet transfer"
            )
        sender = validate_tron_address(sender_address)
        recipient = validate_tron_address(call.recipient_address)
        primary, secondary = await asyncio.gather(
            self._snapshot(
                self.providers.primary,
                call=call,
                sender_address=sender,
                recipient_address=recipient,
                maximum_fee_sun=maximum_fee_sun,
            ),
            self._snapshot(
                self.providers.secondary,
                call=call,
                sender_address=sender,
                recipient_address=recipient,
                maximum_fee_sun=maximum_fee_sun,
            ),
        )
        if self._comparison_key(primary) != self._comparison_key(secondary):
            raise TronResourceProviderError(
                "Independent TRON providers disagree on resource or chain data"
            )
        return replace(
            primary,
            provider_id=(
                f"{self.providers.primary.provider_id}+"
                f"{self.providers.secondary.provider_id}"
            ),
            observed_at=min(primary.observed_at, secondary.observed_at),
        )

    async def unsigned_transaction_for_transfer(
        self,
        *,
        call: TronTransferCall,
        sender_address: str,
        maximum_fee_sun: int,
    ) -> dict[str, object]:
        if (
            call.network_key != TRON_MAINNET_NETWORK_KEY
            or call.contract_address
            != (
                TRON_MAINNET_NATIVE_CONTRACT_MARKER
                if isinstance(call, TronNativeCall)
                else TRON_MAINNET_USDT_CONTRACT
            )
            or type(maximum_fee_sun) is not int
            or maximum_fee_sun <= 0
        ):
            raise TronResourceProviderError(
                "Unsigned transaction request is not an approved TRON transfer"
            )
        sender = validate_tron_address(sender_address)
        if isinstance(call, TronNativeCall):
            method = "wallet/createtransaction"
            contract = {
                "owner_address": sender,
                "to_address": call.recipient_address,
                "amount": call.amount_base_units,
                "visible": True,
            }
        else:
            method = "wallet/triggersmartcontract"
            contract = {
                "owner_address": sender,
                "contract_address": TRON_MAINNET_USDT_CONTRACT,
                "function_selector": "transfer(address,uint256)",
                "parameter": call.calldata[8:],
                "fee_limit": maximum_fee_sun,
                "visible": True,
            }
        try:
            primary_result, secondary_result = await asyncio.gather(
                self.providers.primary.resource_rpc(method, contract),
                self.providers.secondary.resource_rpc(method, contract),
            )
        except (TimeoutError, OSError, TronProviderError) as exc:
            raise TronResourceProviderError(
                "TRON providers did not return an unsigned transaction"
            ) from exc
        primary_raw = self._validated_unsigned_raw_data(
            primary_result,
            call=call,
            sender_address=sender,
            maximum_fee_sun=maximum_fee_sun,
        )
        secondary_raw = self._validated_unsigned_raw_data(
            secondary_result,
            call=call,
            sender_address=sender,
            maximum_fee_sun=maximum_fee_sun,
        )
        if primary_raw != secondary_raw:
            raise TronResourceProviderError(
                "Independent TRON providers disagree on the unsigned transaction"
            )
        return {"raw_data": primary_raw}

    async def _snapshot(
        self,
        provider: TronMainnetReadOnlyProvider,
        *,
        call: TronTransferCall,
        sender_address: str,
        recipient_address: str,
        maximum_fee_sun: int,
    ) -> TronResourceSnapshot:
        sender_request = {"address": sender_address, "visible": True}
        recipient_request = {"address": recipient_address, "visible": True}
        native_transfer = isinstance(call, TronNativeCall)
        if native_transfer:
            transaction_method = "wallet/createtransaction"
            contract = {
                "owner_address": sender_address,
                "to_address": recipient_address,
                "amount": call.amount_base_units,
                "visible": True,
            }
        else:
            transaction_method = "wallet/triggersmartcontract"
            contract = {
                "owner_address": sender_address,
                "contract_address": TRON_MAINNET_USDT_CONTRACT,
                "function_selector": "transfer(address,uint256)",
                "parameter": call.calldata[8:],
                "fee_limit": maximum_fee_sun,
                "visible": True,
            }
        try:
            requests = [
                provider.resource_rpc(transaction_method, contract),
                provider.resource_rpc("wallet/getaccountresource", sender_request),
                provider.resource_rpc("wallet/getaccount", sender_request),
                provider.resource_rpc("wallet/getaccount", recipient_request),
                provider.resource_rpc("wallet/getchainparameters", {}),
            ]
            if not native_transfer:
                requests.insert(
                    0,
                    provider.resource_rpc("wallet/estimateenergy", contract),
                )
            results = await asyncio.gather(*requests)
        except (TimeoutError, OSError, TronProviderError) as exc:
            raise TronResourceProviderError(
                f"TRON resource provider {provider.provider_id} is unavailable"
            ) from exc

        if native_transfer:
            transaction_result, resources, sender, recipient, chain = results
            energy_required = 0
        else:
            energy, transaction_result, resources, sender, recipient, chain = results
            energy_result = energy.get("result")
            if (
                not isinstance(energy_result, dict)
                or energy_result.get("result") is not True
            ):
                raise TronResourceProviderError(
                    "TRON energy simulation was unsuccessful"
                )
            energy_required = _provider_uint(
                energy.get("energy_required"),
                "energy_required",
            )
        raw_data = self._validated_unsigned_raw_data(
            transaction_result,
            call=call,
            sender_address=sender_address,
            maximum_fee_sun=maximum_fee_sun,
        )
        from tronpy.proto import tron_pb2
        from tronpy.proto.transaction import calculate_raw_data_hex

        try:
            calculated_raw_hex = calculate_raw_data_hex(raw_data)
            transaction_raw = tron_pb2.Transaction.raw()
            transaction_raw.ParseFromString(bytes.fromhex(calculated_raw_hex))
            signed_shape = tron_pb2.Transaction()
            signed_shape.raw_data.CopyFrom(transaction_raw)
            signed_shape.signature.append(b"\x00" * 65)
            bandwidth_required = len(signed_shape.SerializeToString())
        except (ValueError, TypeError) as exc:
            raise TronResourceProviderError(
                "TRON unsigned transaction failed local validation"
            ) from exc
        energy_limit = _provider_uint(resources.get("EnergyLimit"), "EnergyLimit")
        energy_used = _provider_uint(resources.get("EnergyUsed"), "EnergyUsed")
        net_limit = _provider_uint(resources.get("NetLimit"), "NetLimit")
        net_used = _provider_uint(resources.get("NetUsed"), "NetUsed")
        free_net_limit = _provider_uint(resources.get("freeNetLimit"), "freeNetLimit")
        free_net_used = _provider_uint(resources.get("freeNetUsed"), "freeNetUsed")
        parameters = chain.get("chainParameter")
        if not isinstance(parameters, list):
            raise TronResourceProviderError("TRON chain parameters are missing")
        chain_values: dict[str, int] = {}
        for item in parameters:
            if not isinstance(item, dict):
                raise TronResourceProviderError("TRON chain parameter is malformed")
            key = item.get("key")
            if not isinstance(key, str):
                raise TronResourceProviderError("TRON chain parameter key is malformed")
            if key in chain_values:
                raise TronResourceProviderError("TRON chain parameters contain duplicates")
            chain_values[key] = _provider_uint(item.get("value"), key)
        energy_fee = 0 if native_transfer else chain_values.get("getEnergyFee")
        bandwidth_fee = chain_values.get("getTransactionFee")
        if (
            energy_fee is None
            or bandwidth_fee is None
            or (not native_transfer and energy_fee <= 0)
            or bandwidth_fee <= 0
        ):
            raise TronResourceProviderError("Current TRON resource prices are unavailable")

        sender_active = _account_exists(sender, sender_address)
        recipient_active = _account_exists(recipient, recipient_address)
        sender_trx_balance_sun = _provider_uint(
            sender.get("balance"),
            "sender TRX balance",
        )
        activation_fee = 0
        if not sender_active or not recipient_active:
            activation_fee = (
                chain_values.get("getCreateNewAccountFeeInSystemContract")
                or chain_values.get("getCreateAccountFee")
                or 0
            )
            if activation_fee <= 0:
                raise TronResourceProviderError(
                    "TRON account activation requirement cannot be priced"
                )
        return TronResourceSnapshot(
            network_key=TRON_MAINNET_NETWORK_KEY,
            token_contract=call.contract_address,
            provider_id=provider.provider_id,
            observed_at=datetime.now(UTC),
            energy_required=energy_required,
            energy_available=max(0, energy_limit - energy_used),
            bandwidth_required=bandwidth_required,
            bandwidth_available=max(0, net_limit - net_used)
            + max(0, free_net_limit - free_net_used),
            energy_fee_sun=energy_fee,
            bandwidth_fee_sun=bandwidth_fee,
            sender_account_active=sender_active,
            recipient_account_active=recipient_active,
            activation_fee_sun=activation_fee,
            sender_trx_balance_sun=sender_trx_balance_sun,
            chain_parameters_hash=hashlib.sha256(
                json.dumps(
                    sorted(chain_values.items()),
                    separators=(",", ":"),
                ).encode("ascii")
            ).hexdigest(),
        )

    @staticmethod
    def _validated_unsigned_raw_data(
        response: dict[str, object],
        *,
        call: TronTransferCall,
        sender_address: str,
        maximum_fee_sun: int,
    ) -> dict[str, object]:
        from tronpy.proto.transaction import calculate_raw_data_hex

        transaction_payload = response.get("transaction")
        trigger_result = response.get("result")
        if (
            (
                trigger_result is not None
                and (
                    not isinstance(trigger_result, dict)
                    or trigger_result.get("result") is not True
                )
            )
            or not isinstance(transaction_payload, dict)
        ):
            raise TronResourceProviderError(
                "TRON transaction simulation was unsuccessful"
            )
        raw_data = transaction_payload.get("raw_data")
        raw_data_hex = transaction_payload.get("raw_data_hex")
        if not isinstance(raw_data, dict) or not isinstance(raw_data_hex, str):
            raise TronResourceProviderError("TRON unsigned transaction is incomplete")
        try:
            validate_unsigned_tron_transfer(
                {"raw_data": raw_data},
                owner_address=sender_address,
                call=call,
                maximum_fee_sun=maximum_fee_sun,
            )
            calculated_raw_hex = calculate_raw_data_hex(raw_data)
        except (ValueError, TypeError) as exc:
            raise TronResourceProviderError(
                "TRON unsigned transaction failed local validation"
            ) from exc
        if calculated_raw_hex.lower() != raw_data_hex.lower():
            raise TronResourceProviderError(
                "TRON provider raw transaction commitment is inconsistent"
            )
        return raw_data

    @staticmethod
    def _comparison_key(snapshot: TronResourceSnapshot) -> tuple[object, ...]:
        return (
            snapshot.network_key,
            snapshot.token_contract,
            snapshot.energy_required,
            snapshot.energy_available,
            snapshot.bandwidth_required,
            snapshot.bandwidth_available,
            snapshot.energy_fee_sun,
            snapshot.bandwidth_fee_sun,
            snapshot.sender_account_active,
            snapshot.recipient_account_active,
            snapshot.activation_fee_sun,
            snapshot.sender_trx_balance_sun,
            snapshot.chain_parameters_hash,
        )


def _provider_uint(value: object, field: str) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    raise TronResourceProviderError(f"TRON provider field {field} is malformed")


def _account_exists(account: dict[str, object], expected_address: str) -> bool:
    address = account.get("address")
    if address is None:
        return False
    if not isinstance(address, str) or not address:
        raise TronResourceProviderError("TRON account address is malformed")
    try:
        canonical = validate_tron_address(address)
    except ValueError:
        if len(address) != 42 or address[:2].lower() != "41":
            raise TronResourceProviderError("TRON account address is malformed") from None
        try:
            canonical = validate_tron_address(
                to_base58check_address(bytes.fromhex(address))
            )
        except (ValueError, TypeError):
            raise TronResourceProviderError("TRON account address is malformed") from None
    if canonical != expected_address:
        raise TronResourceProviderError("TRON account response belongs to another address")
    return True
