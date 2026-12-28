from __future__ import annotations

from types import SimpleNamespace

import pytest
from tronpy.keys import to_base58check_address

from app.blockchain.services.registry import AdapterRegistry
from app.core.config import get_settings
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
    TronMainnetIdentityError,
    is_tron_mainnet_network,
    validate_mainnet_usdt_identity,
)
from app.core.tron_trc20 import (
    TRC20_TRANSFER_TOPIC,
    TronTransferValidationError,
    encode_trc20_transfer_calldata,
    parse_mainnet_usdt_transfer_event,
)
from app.database.enums import AssetKind
from app.services.financial_ledger_service import _validate_tron_deposit_asset
from app.services.tron_deposit_observer import TronDepositObserver


def _address(index: int) -> str:
    return to_base58check_address(b"\x41" + index.to_bytes(20, "big"))


def _validate_identity(
    *,
    network_key: str = TRON_MAINNET_NETWORK_KEY,
    network_family: str = "tron",
    chain_id: int | None = None,
    is_testnet: bool = False,
    network_active: bool = False,
    token_symbol: str = "USDT",
    token_kind: str = "trc20",
    token_contract_address: str = TRON_MAINNET_USDT_CONTRACT,
    token_decimals: int = TRON_MAINNET_USDT_DECIMALS,
    token_active: bool = False,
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


def test_mainnet_usdt_identity_requires_exact_disabled_configuration() -> None:
    _validate_identity()

    invalid_identities = (
        lambda: _validate_identity(network_key="tron_shasta", is_testnet=True),
        lambda: _validate_identity(network_family="evm"),
        lambda: _validate_identity(chain_id=1),
        lambda: _validate_identity(token_symbol="USDC"),
        lambda: _validate_identity(token_kind="erc20"),
        lambda: _validate_identity(token_contract_address=_address(7)),
        lambda: _validate_identity(token_decimals=18),
        lambda: _validate_identity(network_active=True),
        lambda: _validate_identity(token_active=True),
    )
    for validate in invalid_identities:
        with pytest.raises(TronMainnetIdentityError):
            validate()


def test_tron_deposit_observer_accepts_active_route_identity() -> None:
    network = SimpleNamespace(
        key=TRON_MAINNET_NETWORK_KEY,
        network_family="tron",
        chain_id=None,
        is_testnet=False,
        is_active=True,
        confirmations=19,
    )
    tokens = {
        "USDT": SimpleNamespace(
            kind=AssetKind.TRC20,
            contract_address=TRON_MAINNET_USDT_CONTRACT,
            decimals=TRON_MAINNET_USDT_DECIMALS,
            is_active=True,
        ),
        "TRX": SimpleNamespace(
            kind=AssetKind.NATIVE,
            contract_address=None,
            decimals=6,
            is_active=True,
        ),
    }

    TronDepositObserver._validate_identity(
        SimpleNamespace(address=_address(11)),
        network,
        tokens,
    )


def test_tron_ledger_asset_validation_is_independent_of_route_activation() -> None:
    network = SimpleNamespace(
        key=TRON_MAINNET_NETWORK_KEY,
        network_family="tron",
        chain_id=None,
        is_testnet=False,
        is_active=True,
    )
    token = SimpleNamespace(
        symbol="USDT",
        kind=AssetKind.TRC20,
        contract_address=TRON_MAINNET_USDT_CONTRACT,
        decimals=TRON_MAINNET_USDT_DECIMALS,
        is_active=True,
    )
    observation = SimpleNamespace(
        token_contract_address=TRON_MAINNET_USDT_CONTRACT,
        event_topic=TRC20_TRANSFER_TOPIC,
        token_decimals=TRON_MAINNET_USDT_DECIMALS,
    )

    assert _validate_tron_deposit_asset(network, token, observation) == 6


def test_mainnet_identity_has_read_only_runtime_adapter_only_in_mainnet_mode() -> None:
    settings = get_settings().model_copy(
        update={
            "network_mode": "mainnet",
            "tron_mainnet_rpc_url": "https://api.trongrid.io",
            "tron_mainnet_secondary_rpc_url": "https://tron-secondary.example",
        }
    )
    adapter = AdapterRegistry(settings).get(TRON_MAINNET_NETWORK_KEY, None, "TRX")
    assert adapter.network_key == TRON_MAINNET_NETWORK_KEY
    assert not hasattr(adapter, "send_transaction")

    with pytest.raises(ValueError, match="Mainnet mode"):
        AdapterRegistry(get_settings()).get(TRON_MAINNET_NETWORK_KEY, None, "TRX")


def test_tron_mainnet_network_identity_is_distinct_from_shasta() -> None:
    assert is_tron_mainnet_network(
        type(
            "Network",
            (),
            {
                "key": "tron_mainnet",
                "network_family": "tron",
                "chain_id": None,
                "native_symbol": "TRX",
                "is_testnet": False,
            },
        )()
    )
    for values in (
        {"key": "tron_shasta", "is_testnet": True},
        {"key": "tron_mainnet", "is_testnet": True},
        {"key": "tron_mainnet", "chain_id": 1},
        {"key": "tron_mainnet", "native_symbol": "USDT"},
    ):
        base = {
            "key": "tron_mainnet",
            "network_family": "tron",
            "chain_id": None,
            "native_symbol": "TRX",
            "is_testnet": False,
        }
        base.update(values)
        assert not is_tron_mainnet_network(type("Network", (), base)())


def test_trc20_transfer_calldata_uses_canonical_address_and_exact_uint256() -> None:
    recipient = _address(8)
    amount = 40_000_000
    calldata = encode_trc20_transfer_calldata(recipient, amount)

    assert len(calldata) == 68
    assert calldata[:4] == bytes.fromhex("a9059cbb")
    assert calldata[4:16] == b"\x00" * 12
    assert calldata[16:36] == bytes.fromhex("00" * 19 + "08")
    assert int.from_bytes(calldata[36:], "big") == amount

    for invalid in (0, -1, True, 1 << 256, "1", 1.0):
        with pytest.raises(TronTransferValidationError):
            encode_trc20_transfer_calldata(recipient, invalid)
    with pytest.raises(TronTransferValidationError):
        encode_trc20_transfer_calldata("not-an-address", amount)


def _transfer_event() -> dict[str, object]:
    return {
        "network_key": TRON_MAINNET_NETWORK_KEY,
        "contract_address": TRON_MAINNET_USDT_CONTRACT,
        "event_name": "Transfer",
        "event_topic": (
            "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
        ),
        "transaction_hash": "a" * 64,
        "event_index": 0,
        "block_number": 10,
        "block_id": "b" * 64,
        "sender": _address(9),
        "recipient": _address(10),
        "amount_base_units": 40_000_000,
    }


def test_mainnet_transfer_event_validation_binds_identity_and_wallet() -> None:
    event = parse_mainnet_usdt_transfer_event(
        _transfer_event(),
        expected_recipient=_address(10),
    )

    assert event.transaction_hash == "a" * 64
    assert event.event_index == 0
    assert event.block_number == 10
    assert event.block_id == "b" * 64
    assert event.recipient == _address(10)
    assert event.amount_base_units == 40_000_000

    invalid_events = (
        {"network_key": "tron_shasta"},
        {"contract_address": _address(11)},
        {"event_name": "Approval"},
        {"transaction_hash": "not-a-hash"},
        {"event_index": -1},
        {"block_number": 0},
        {"amount_base_units": 0},
    )
    for changed in invalid_events:
        candidate = _transfer_event()
        candidate.update(changed)
        with pytest.raises(TronTransferValidationError):
            parse_mainnet_usdt_transfer_event(
                candidate,
                expected_recipient=_address(10),
            )
    with pytest.raises(TronTransferValidationError):
        parse_mainnet_usdt_transfer_event(
            _transfer_event(),
            expected_recipient=_address(12),
        )
