from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from eth_account import Account
from web3 import Web3

from app.blockchain.adapters.evm import EvmAdapter
from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.security import KeyVault, generate_encryption_key
from app.services.limits_service import LimitsService
from app.services.transaction_service import TransactionService


def test_validate_address_checksum() -> None:
    adapter = EvmAdapter(
        "https://ethereum-sepolia-rpc.publicnode.com",
        chain_id=11155111,
        native_symbol="ETH",
    )
    addr = "0x9858effd232b4033e47d90003d41ec34ecaeda94"
    checksum = adapter.validate_address(addr)
    assert checksum == Web3.to_checksum_address(addr)
    with pytest.raises(ValueError):
        adapter.validate_address("not-an-address")


@pytest.mark.asyncio
async def test_evm_adapter_rejects_rpc_with_wrong_testnet_chain_id() -> None:
    adapter = EvmAdapter(
        "https://ethereum-sepolia-rpc.publicnode.com",
        chain_id=11155111,
        native_symbol="ETH",
    )
    adapter._run = AsyncMock(return_value=1)  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="RPC chain ID"):
        await adapter.verify_network_identity()


@pytest.mark.asyncio
async def test_evm_adapter_accepts_approved_testnet_chain_id() -> None:
    adapter = EvmAdapter(
        "https://ethereum-sepolia-rpc.publicnode.com",
        chain_id=11155111,
        native_symbol="ETH",
    )
    adapter._run = AsyncMock(return_value=11155111)  # type: ignore[method-assign]

    await adapter.verify_network_identity()

    adapter._run.assert_awaited_once()


def test_adapter_registry_dispatches_only_shasta_without_numeric_chain_id() -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
        TRON_SHASTA_RPC_URL="https://api.shasta.trongrid.io",
    )
    adapter = AdapterRegistry(settings).get("tron_shasta", None, "TRX")
    assert adapter.network_key == "tron_shasta"
    with pytest.raises(ValueError, match="does not have a numeric chain ID"):
        AdapterRegistry(settings).get("unknown", None, "TRX")


def test_solana_testnet_configuration_defaults_to_devnet() -> None:
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
    )
    assert settings.rpc_for("solana") == "https://api.devnet.solana.com"

    adapter = AdapterRegistry(settings).get("solana", 103, "SOL")
    assert adapter.expected_testnet is True


def test_key_vault_roundtrip() -> None:
    class S:
        encryption_key = generate_encryption_key()

    vault = KeyVault(S())  # type: ignore[arg-type]
    account = Account.create()
    secret = account.key.hex()
    token = vault.encrypt(secret)
    assert token != secret
    assert vault.decrypt(token) == secret


def test_humanize_errors() -> None:
    assert "Недостаточно средств" in TransactionService._humanize_error(
        Exception("insufficient funds")
    )
    assert "предыдущую отправку" in TransactionService._humanize_error(
        Exception("nonce too low")
    )
    assert "комиссию сети" in TransactionService._humanize_error(
        Exception("gas required exceeds")
    )


@pytest.mark.asyncio
async def test_limits_block_denylisted_address() -> None:
    session = MagicMock()
    settings = MagicMock(
        withdrawal_per_tx_limit=500,
        withdrawal_daily_limit=1000,
    )
    service = LimitsService(session, settings)
    service.denylist.is_blocked = MagicMock(return_value=True)  # type: ignore[method-assign]

    # patch async
    async def blocked(_: str) -> bool:
        return True

    service.denylist.is_blocked = blocked  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="blocked"):
        await service.assert_can_withdraw(
            user_id=1,
            to_address="0xabc",
            amount=Decimal("1"),
            amount_usd=Decimal("1"),
        )


@pytest.mark.asyncio
async def test_limits_per_tx() -> None:
    session = MagicMock()

    async def scalar(*_a, **_k):
        return 0

    session.scalar = scalar
    settings = MagicMock(withdrawal_per_tx_limit=10, withdrawal_daily_limit=1000)
    service = LimitsService(session, settings)

    async def not_blocked(_: str) -> bool:
        return False

    service.denylist.is_blocked = not_blocked  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="per-transaction"):
        await service.assert_can_withdraw(
            user_id=1,
            to_address="0xabc",
            amount=Decimal("1"),
            amount_usd=Decimal("50"),
        )


def test_parse_fee_estimate_units() -> None:
    from app.blockchain.adapters.base import FeeEstimate

    fee = FeeEstimate(
        gas_limit=21000,
        max_fee_per_gas_wei=10**9,
        max_priority_fee_per_gas_wei=10**8,
        estimated_fee_native=Decimal("0.000021"),
        native_symbol="ETH",
    )
    assert fee.estimated_fee_native > 0


def test_platform_fee_usd_to_asset() -> None:
    from app.services.fee_service import FeeService

    class S:
        transfer_fee_usd = 1.5
        fee_collector_telegram_id = 8635213241

        @property
        def fee_collector_id(self) -> int:
            return 8635213241

    svc = FeeService(MagicMock(), S())  # type: ignore[arg-type]
    assert svc.fee_usd == Decimal("1.50")
    assert svc.fee_in_asset(symbol="USDT", unit_price_usd=None) == Decimal("1.5")
    assert svc.fee_in_asset(symbol="ETH", unit_price_usd=Decimal("3000")) == Decimal("0.000500")
    with pytest.raises(ValueError, match="нет цены"):
        svc.fee_in_asset(symbol="ETH", unit_price_usd=None)
