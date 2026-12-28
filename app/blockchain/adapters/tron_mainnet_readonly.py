from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from tronpy.keys import to_base58check_address, to_raw_address

from app.core.config import Settings
from app.core.tron_mainnet import (
    TRON_MAINNET_USDT_CONTRACT,
    validate_mainnet_usdt_identity,
)
from app.core.tron_trc20 import (
    TRC20_TRANSFER_TOPIC,
    TronTransferEvent,
    TronTransferValidationError,
    parse_mainnet_usdt_transfer_event,
)
from app.services.tron_wallet import validate_tron_address

_HEX_32 = re.compile(r"[0-9a-fA-F]{64}\Z")
_HEX_ADDRESS = re.compile(r"[0-9a-fA-F]{40}\Z")
_HEX_BYTES = re.compile(r"(?:[0-9a-fA-F]{2})*\Z")


class TronProviderError(RuntimeError):
    """Raised when a configured TRON Mainnet provider is unavailable or malformed."""


class TronProviderDisagreement(TronProviderError):
    """Raised when independent TRON providers return conflicting chain evidence."""


@dataclass(frozen=True)
class TronNativeTransfer:
    contract_index: int
    owner_address: str
    recipient_address: str
    amount_sun: int


@dataclass(frozen=True)
class TronBlockTransaction:
    transaction_hash: str
    trigger_contract_addresses: tuple[str, ...]
    native_transfers: tuple[TronNativeTransfer, ...] = ()


@dataclass(frozen=True)
class TronBlock:
    number: int
    block_id: str
    transactions: tuple[TronBlockTransaction, ...]
    parent_hash: str | None = None


@dataclass(frozen=True)
class TronLog:
    address: str
    topics: tuple[str, ...]
    data: str
    index: int


@dataclass(frozen=True)
class TronTransactionInfo:
    transaction_hash: str
    block_number: int
    contract_address: str | None
    succeeded: bool
    logs: tuple[TronLog, ...]
    fee_sun: int | None = None


class TronMainnetReadOnlyProvider:
    """Read-only HTTP adapter; returned provider JSON is evidence, not cryptographic proof."""

    def __init__(
        self,
        *,
        provider_id: str,
        endpoint: str,
        api_key: str = "",
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.hostname.lower() in {"api.shasta.trongrid.io", "nile.trongrid.io"}
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("TRON Mainnet provider must use an explicit Mainnet HTTPS endpoint")
        if not provider_id.strip() or len(provider_id) > 64:
            raise ValueError("Provider identifier must be 1 to 64 characters")
        if not 0.5 <= timeout_seconds <= 30:
            raise ValueError("Provider timeout must be between 0.5 and 30 seconds")
        if type(max_retries) is not int or not 0 <= max_retries <= 3:
            raise ValueError("Provider retries must be between 0 and 3")

        self.provider_id = provider_id.strip()
        self.endpoint = endpoint.rstrip("/")
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.transport = transport

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        secondary: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> TronMainnetReadOnlyProvider:
        endpoint = (
            settings.tron_mainnet_secondary_rpc_url
            if secondary
            else settings.tron_mainnet_rpc_url
        )
        key = (
            settings.tron_mainnet_secondary_api_key
            if secondary
            else settings.tron_mainnet_api_key
        )
        configured_provider_id = (
            settings.tron_mainnet_secondary_provider_id
            if secondary
            else settings.tron_mainnet_primary_provider_id
        )
        if not endpoint:
            provider_name = "secondary " if secondary else ""
            raise ValueError(f"TRON Mainnet {provider_name}provider endpoint is not configured")
        return cls(
            provider_id=(
                configured_provider_id.strip()
                or ("secondary" if secondary else "primary")
            ),
            endpoint=endpoint,
            api_key=key.get_secret_value(),
            timeout_seconds=settings.tron_mainnet_request_timeout_seconds,
            max_retries=settings.tron_mainnet_max_retries,
            transport=transport,
        )

    async def get_head(self, *, solidified: bool) -> TronBlock:
        path = "walletsolidity/getnowblock" if solidified else "wallet/getnowblock"
        return self._parse_block(await self._post(path, {}), expected_number=None)

    async def resource_rpc(
        self,
        method: str,
        payload: dict[str, object],
    ) -> dict[str, object]:
        if method not in {
            "wallet/estimateenergy",
            "wallet/triggersmartcontract",
            "wallet/createtransaction",
            "wallet/getaccountresource",
            "wallet/getaccount",
            "wallet/getchainparameters",
            "walletsolidity/getaccount",
            "walletsolidity/getcontract",
            "wallet/getcontract",
            "walletsolidity/triggerconstantcontract",
        }:
            raise ValueError("Unsupported read-only TRON resource method")
        return await self._post(method, payload)

    async def get_block(self, number: int, *, solidified: bool = False) -> TronBlock:
        if type(number) is not int or number < 0:
            raise ValueError("Block number must be a nonnegative integer")
        path = (
            "walletsolidity/getblockbynum"
            if solidified
            else "wallet/getblockbynum"
        )
        return self._parse_block(
            await self._post(path, {"num": number}),
            expected_number=number,
        )

    async def get_transaction_info(
        self,
        transaction_hash: str,
        *,
        solidified: bool = False,
    ) -> TronTransactionInfo:
        info = await self.get_transaction_info_if_present(
            transaction_hash,
            solidified=solidified,
        )
        if info is None:
            raise TronProviderError("Provider has no transaction information for this ID")
        return info

    async def get_transaction_info_if_present(
        self,
        transaction_hash: str,
        *,
        solidified: bool = False,
    ) -> TronTransactionInfo | None:
        if _HEX_32.fullmatch(transaction_hash) is None:
            raise ValueError("Transaction hash must be 32-byte hexadecimal data")
        path = (
            "walletsolidity/gettransactioninfobyid"
            if solidified
            else "wallet/gettransactioninfobyid"
        )
        response = await self._post(path, {"value": transaction_hash.lower()})
        if (
            response.get("id") is None
            and response.get("receipt") is None
            and response.get("blockNumber") is None
        ):
            return None
        return self._parse_transaction_info(response, transaction_hash)

    @staticmethod
    def _parse_transaction_info(
        response: dict[str, object],
        requested_hash: str,
    ) -> TronTransactionInfo:
        returned_hash = _required_hash(response.get("id"), "transaction info ID")
        if returned_hash != requested_hash.lower():
            raise TronProviderError("Provider transaction identity did not match the request")
        block_number = _required_uint(response.get("blockNumber"), "transaction block number")
        receipt = response.get("receipt")
        if not isinstance(receipt, Mapping):
            raise TronProviderError("Provider transaction receipt is missing")
        overall_result = response.get("result")
        if overall_result not in {None, "SUCESS", "FAILED"}:
            raise TronProviderError("Provider transaction execution result is invalid")
        receipt_result = receipt.get("result")
        if not isinstance(receipt_result, str):
            raise TronProviderError("Provider transaction result is invalid")
        contract_address_value = response.get("contract_address")
        if contract_address_value in (None, ""):
            contract_address = None
        elif isinstance(contract_address_value, str):
            contract_address = _contract_address_base58(contract_address_value)
        else:
            raise TronProviderError("Provider transaction contract address is malformed")
        raw_logs = response.get("log")
        if raw_logs is None:
            raw_logs = []
        if not isinstance(raw_logs, list):
            raise TronProviderError("Provider transaction logs are malformed")
        logs = tuple(TronMainnetReadOnlyProvider._parse_log(item, index) for index, item in enumerate(raw_logs))
        fee_value = response.get("fee")
        fee_sun = (
            _required_uint(fee_value, "transaction fee")
            if fee_value is not None
            else None
        )
        return TronTransactionInfo(
            transaction_hash=returned_hash,
            block_number=block_number,
            contract_address=contract_address,
            succeeded=overall_result != "FAILED" and receipt_result == "SUCCESS",
            logs=logs,
            fee_sun=fee_sun,
        )

    def transfer_events(
        self,
        transaction_info: TronTransactionInfo,
        *,
        block_id: str,
        expected_recipient: str | None = None,
    ) -> tuple[TronTransferEvent, ...]:
        contract_raw = to_raw_address(TRON_MAINNET_USDT_CONTRACT)[1:].hex()
        matching_events: list[TronTransferEvent] = []
        if (
            not transaction_info.succeeded
            or transaction_info.contract_address is None
            or to_raw_address(transaction_info.contract_address)[1:].hex() != contract_raw
        ):
            return ()

        for log in transaction_info.logs:
            log_address = _contract_address_hex(log.address)
            if log_address != contract_raw:
                continue
            if not log.topics or log.topics[0].lower() != TRC20_TRANSFER_TOPIC:
                continue
            if len(log.topics) != 3:
                raise TronProviderError("USDT Transfer log has an invalid topic count")
            sender = _decode_topic_address(log.topics[1], "Transfer sender")
            recipient = _decode_topic_address(log.topics[2], "Transfer recipient")
            if _HEX_32.fullmatch(log.data) is None:
                raise TronProviderError("USDT Transfer log data is malformed")
            amount = int(log.data, 16)
            try:
                event = parse_mainnet_usdt_transfer_event(
                    {
                        "network_key": "tron_mainnet",
                        "contract_address": TRON_MAINNET_USDT_CONTRACT,
                        "event_name": "Transfer",
                        "event_topic": log.topics[0],
                        "transaction_hash": transaction_info.transaction_hash,
                        "event_index": log.index,
                        "block_number": transaction_info.block_number,
                        "block_id": block_id,
                        "sender": sender,
                        "recipient": recipient,
                        "amount_base_units": amount,
                    },
                    expected_recipient=expected_recipient or recipient,
                )
            except TronTransferValidationError as exc:
                raise TronProviderError("USDT Transfer log failed strict validation") from exc
            matching_events.append(event)

        identities = {
            (event.transaction_hash, event.event_index) for event in matching_events
        }
        if len(identities) != len(matching_events):
            raise TronProviderError("Provider returned duplicate Transfer logs")
        return tuple(matching_events)

    async def _post(self, path: str, payload: dict[str, object]) -> dict[str, object]:
        url = f"{self.endpoint}/{path}"
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["TRON-PRO-API-KEY"] = self.api_key

        for attempt in range(self.max_retries + 1):
            try:
                async with httpx.AsyncClient(
                    timeout=self.timeout_seconds,
                    follow_redirects=False,
                    transport=self.transport,
                ) as client:
                    response = await client.post(url, json=payload, headers=headers)
            except httpx.RequestError as exc:
                if attempt < self.max_retries:
                    await asyncio.sleep(min(0.1 * (attempt + 1), 0.3))
                    continue
                raise TronProviderError(
                    f"Provider {self.provider_id} request failed"
                ) from exc
            if response.status_code in {408, 429} or response.status_code >= 500:
                if attempt < self.max_retries:
                    await asyncio.sleep(min(0.1 * (attempt + 1), 0.3))
                    continue
            if not response.is_success:
                raise TronProviderError(
                    f"Provider {self.provider_id} returned HTTP {response.status_code}"
                )
            try:
                data = response.json()
            except ValueError as exc:
                raise TronProviderError("Provider returned invalid JSON") from exc
            if not isinstance(data, dict):
                raise TronProviderError("Provider response must be a JSON object")
            if "Error" in data or data.get("result") is False:
                raise TronProviderError("Provider reported an unsuccessful RPC result")
            return data
        raise TronProviderError(f"Provider {self.provider_id} request retries were exhausted")

    @staticmethod
    def _parse_block(
        response: dict[str, object],
        *,
        expected_number: int | None,
    ) -> TronBlock:
        block_id = _required_hash(response.get("blockID"), "block ID")
        header = response.get("block_header")
        if not isinstance(header, Mapping):
            raise TronProviderError("Provider block header is missing")
        raw_data = header.get("raw_data")
        if not isinstance(raw_data, Mapping):
            raise TronProviderError("Provider block header data is missing")
        number = _required_uint(raw_data.get("number"), "block number")
        parent_value = raw_data.get("parentHash")
        if parent_value is None:
            if number != 0:
                raise TronProviderError("Provider block parent hash is missing")
            parent_hash = None
        else:
            parent_hash = _required_hash(parent_value, "parent block hash")
        if expected_number is not None and number != expected_number:
            raise TronProviderError("Provider returned a different block number")
        transactions = response.get("transactions", [])
        if not isinstance(transactions, list):
            raise TronProviderError("Provider block transactions are malformed")
        parsed_transactions: list[TronBlockTransaction] = []
        for transaction in transactions:
            if not isinstance(transaction, Mapping):
                raise TronProviderError("Provider block contains a malformed transaction")
            transaction_hash = _required_hash(
                transaction.get("txID"),
                "block transaction ID",
            )
            raw_data = transaction.get("raw_data")
            if not isinstance(raw_data, Mapping):
                raise TronProviderError("Provider block transaction body is missing")
            contracts = raw_data.get("contract")
            if not isinstance(contracts, list) or not contracts:
                raise TronProviderError("Provider block transaction contracts are malformed")
            trigger_addresses: list[str] = []
            native_transfers: list[TronNativeTransfer] = []
            for contract_index, contract in enumerate(contracts):
                if not isinstance(contract, Mapping):
                    raise TronProviderError("Provider block contract is malformed")
                contract_type = contract.get("type")
                if contract_type == "TransferContract":
                    parameter = contract.get("parameter")
                    if not isinstance(parameter, Mapping):
                        raise TronProviderError("Provider native-transfer parameter is malformed")
                    value = parameter.get("value")
                    if not isinstance(value, Mapping):
                        raise TronProviderError("Provider native-transfer value is malformed")
                    owner = _account_address(value.get("owner_address"), "sender")
                    recipient = _account_address(value.get("to_address"), "recipient")
                    amount_sun = _required_uint(value.get("amount"), "native transfer amount")
                    native_transfers.append(
                        TronNativeTransfer(
                            contract_index=contract_index,
                            owner_address=owner,
                            recipient_address=recipient,
                            amount_sun=amount_sun,
                        )
                    )
                    continue
                if contract_type != "TriggerSmartContract":
                    continue
                parameter = contract.get("parameter")
                if not isinstance(parameter, Mapping):
                    raise TronProviderError("Provider smart-contract parameter is malformed")
                value = parameter.get("value")
                if not isinstance(value, Mapping):
                    raise TronProviderError("Provider smart-contract value is malformed")
                address = value.get("contract_address")
                if not isinstance(address, str):
                    raise TronProviderError("Provider smart-contract address is missing")
                trigger_addresses.append(_contract_address_base58(address))
            parsed_transactions.append(
                TronBlockTransaction(
                    transaction_hash,
                    tuple(trigger_addresses),
                    tuple(native_transfers),
                )
            )
        hashes = [item.transaction_hash for item in parsed_transactions]
        if len(set(hashes)) != len(hashes):
            raise TronProviderError("Provider block contains duplicate transaction IDs")
        return TronBlock(
            number,
            block_id.lower(),
            tuple(parsed_transactions),
            parent_hash,
        )

    @staticmethod
    def _parse_log(value: object, index: int) -> TronLog:
        if not isinstance(value, Mapping):
            raise TronProviderError("Provider transaction contains a malformed log")
        address = value.get("address")
        if not isinstance(address, str) or _HEX_ADDRESS.fullmatch(address) is None:
            raise TronProviderError("Provider log contract address is malformed")
        raw_topics = value.get("topics")
        if not isinstance(raw_topics, list):
            raise TronProviderError("Provider log topics are malformed")
        topics = tuple(_required_hash(topic, "log topic") for topic in raw_topics)
        data = value.get("data")
        if (
            not isinstance(data, str)
            or len(data) > 8192
            or _HEX_BYTES.fullmatch(data) is None
        ):
            raise TronProviderError("Provider log data is malformed")
        return TronLog(address.lower(), topics, data.lower(), index)


class TronMainnetProviderPair:
    def __init__(
        self,
        primary: TronMainnetReadOnlyProvider,
        secondary: TronMainnetReadOnlyProvider,
    ) -> None:
        primary_host = urlsplit(primary.endpoint).hostname
        secondary_host = urlsplit(secondary.endpoint).hostname
        if (
            primary.endpoint.rstrip("/").lower()
            == secondary.endpoint.rstrip("/").lower()
            or (
                primary_host is not None
                and secondary_host is not None
                and primary_host.lower().rstrip(".")
                == secondary_host.lower().rstrip(".")
            )
            or primary.provider_id.lower() == secondary.provider_id.lower()
        ):
            raise ValueError("TRON Mainnet cross-check providers must be independent endpoints")
        self.primary = primary
        self.secondary = secondary

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        primary_transport: httpx.AsyncBaseTransport | None = None,
        secondary_transport: httpx.AsyncBaseTransport | None = None,
    ) -> TronMainnetProviderPair:
        primary_host = urlsplit(settings.tron_mainnet_rpc_url).hostname
        if primary_host is None or primary_host.lower().rstrip(".") != "api.trongrid.io":
            raise ValueError(
                "TRON Mainnet primary RPC must use the official TronGrid Mainnet identity endpoint"
            )
        return cls(
            TronMainnetReadOnlyProvider.from_settings(
                settings,
                transport=primary_transport,
            ),
            TronMainnetReadOnlyProvider.from_settings(
                settings,
                secondary=True,
                transport=secondary_transport,
            ),
        )

    async def get_head(self, *, solidified: bool) -> TronBlock:
        primary, secondary = await asyncio.gather(
            self.primary.get_head(solidified=solidified),
            self.secondary.get_head(solidified=solidified),
        )
        if primary == secondary:
            return primary
        # Independent providers can be a few blocks apart while both are healthy.
        # Compare the lower common block instead of treating normal head lag as a conflict.
        lag = abs(primary.number - secondary.number)
        if primary.number == secondary.number or lag > 32:
            self._require_match(primary, secondary, "head")
        common = min(primary.number, secondary.number)
        primary_common, secondary_common = await asyncio.gather(
            self.primary.get_block(common, solidified=solidified),
            self.secondary.get_block(common, solidified=solidified),
        )
        self._require_match(primary_common, secondary_common, "head")
        return primary_common

    async def get_block(self, number: int, *, solidified: bool = False) -> TronBlock:
        primary, secondary = await asyncio.gather(
            self.primary.get_block(number, solidified=solidified),
            self.secondary.get_block(number, solidified=solidified),
        )
        self._require_match(primary, secondary, f"block {number}")
        return primary

    async def get_transaction_info(
        self,
        transaction_hash: str,
        *,
        solidified: bool = False,
    ) -> TronTransactionInfo:
        primary, secondary = await asyncio.gather(
            self.primary.get_transaction_info(
                transaction_hash,
                solidified=solidified,
            ),
            self.secondary.get_transaction_info(
                transaction_hash,
                solidified=solidified,
            ),
        )
        if primary != secondary:
            raise TronProviderDisagreement(
                "Independent providers returned conflicting transaction data"
            )
        return primary

    async def get_transaction_info_if_present(
        self,
        transaction_hash: str,
        *,
        solidified: bool = False,
    ) -> TronTransactionInfo | None:
        primary, secondary = await asyncio.gather(
            self.primary.get_transaction_info_if_present(
                transaction_hash,
                solidified=solidified,
            ),
            self.secondary.get_transaction_info_if_present(
                transaction_hash,
                solidified=solidified,
            ),
        )
        if primary != secondary:
            raise TronProviderDisagreement(
                "Independent providers disagree on transaction inclusion"
            )
        return primary

    @staticmethod
    def _require_match(primary: TronBlock, secondary: TronBlock, subject: str) -> None:
        if primary != secondary:
            raise TronProviderDisagreement(
                f"Independent providers returned conflicting {subject} data"
            )


def validate_mainnet_provider_identity(
    *,
    network_key: str,
    network_family: str,
    chain_id: int | None,
    is_testnet: bool,
    network_active: bool,
    token_symbol: str,
    token_kind: str,
    token_contract_address: str,
    token_decimals: int,
    token_active: bool,
) -> None:
    validate_mainnet_usdt_identity(
        network_key=network_key,
        network_family=network_family,
        chain_id=chain_id,
        is_testnet=is_testnet,
        network_active=network_active,
        token_symbol=token_symbol,
        token_kind=token_kind,
        token_contract_address=token_contract_address,
        token_decimals=token_decimals,
        token_active=token_active,
    )


def _required_hash(value: object, field: str) -> str:
    if not isinstance(value, str) or _HEX_32.fullmatch(value) is None:
        raise TronProviderError(f"Provider {field} is malformed")
    return value.lower()


def _required_uint(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise TronProviderError(f"Provider {field} is malformed")
    return value


def _contract_address_hex(value: str) -> str:
    if len(value) == 40 and _HEX_ADDRESS.fullmatch(value) is not None:
        return value.lower()
    if len(value) == 42 and value[:2].lower() == "41" and _HEX_ADDRESS.fullmatch(value[2:]):
        return value[2:].lower()
    else:
        raise TronProviderError("Provider log contract address is malformed")


def _contract_address_base58(value: str) -> str:
    if not isinstance(value, str) or len(value) != 42 or value[:2].lower() != "41":
        raise TronProviderError("Provider TRON contract address is malformed")
    try:
        return validate_tron_address(to_base58check_address(bytes.fromhex(value)))
    except (ValueError, TypeError) as exc:
        raise TronProviderError("Provider TRON contract address is malformed") from exc


def _account_address(value: object, field: str) -> str:
    if not isinstance(value, str) or len(value) != 42 or value[:2].lower() != "41":
        raise TronProviderError(f"Provider native-transfer {field} address is malformed")
    try:
        return validate_tron_address(to_base58check_address(bytes.fromhex(value)))
    except (ValueError, TypeError) as exc:
        raise TronProviderError(
            f"Provider native-transfer {field} address is malformed"
        ) from exc


def _decode_topic_address(value: str, field: str) -> str:
    if _HEX_32.fullmatch(value) is None:
        raise TronProviderError(f"Provider {field} topic is malformed")
    raw = bytes.fromhex(value)
    if raw[:12] != b"\x00" * 12:
        raise TronProviderError(f"Provider {field} topic is not canonically encoded")
    address = to_base58check_address(b"\x41" + raw[-20:])
    try:
        return validate_tron_address(address)
    except ValueError as exc:
        raise TronProviderError(f"Provider {field} topic is invalid") from exc
