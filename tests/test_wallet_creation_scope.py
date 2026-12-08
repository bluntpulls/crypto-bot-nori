from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.routes import wallets as wallets_api
from app.core.config import get_settings
from app.core.tron_mainnet import TRON_MAINNET_USDT_CONTRACT
from app.database.enums import AssetKind, UserStatus, WalletMode
from app.database.models import User, Wallet
from app.services import wallet_service as wallet_service_module
from app.services.balance_service import BalanceService
from app.services.check_service import CheckService
from app.services.wallet_service import WalletService, available_wallet_routes

ROOT = Path(__file__).resolve().parents[1]


def test_tron_mainnet_private_key_unlock_is_fail_closed() -> None:
    settings = MagicMock(
        custodial_enabled=True,
        is_testnet=False,
    )
    wallet = Wallet(
        mode=WalletMode.CUSTODIAL,
        encrypted_tron_key="encrypted-test-key",
    )
    service = WalletService(MagicMock(), settings, MagicMock())

    with pytest.raises(PermissionError, match="external signer"):
        service.unlock_tron_key(wallet)


@pytest.mark.asyncio
async def test_wallet_options_return_only_service_approved_routes(monkeypatch) -> None:
    network = SimpleNamespace(
        key="eth_sepolia",
        name="Ethereum Sepolia",
        id=11,
    )
    token = SimpleNamespace(id=21, symbol="ETH", decimals=18)
    settings = SimpleNamespace(is_testnet=True)
    calls = {}

    class FakeNetworkRepository:
        def __init__(self, session) -> None:
            calls["session"] = session

        async def list_active(self, is_testnet):
            calls["is_testnet"] = is_testnet
            return [network]

    monkeypatch.setattr(wallets_api, "NetworkRepository", FakeNetworkRepository)
    monkeypatch.setattr(wallets_api, "AdapterRegistry", lambda _settings: object())
    monkeypatch.setattr(
        wallets_api,
        "available_wallet_routes",
        lambda networks, _settings, _adapters: [(networks[0], token)],
    )

    result = await wallets_api.wallet_options("db-session", settings, object())

    assert result == [
        {
            "network_key": "eth_sepolia",
            "network_name": "Ethereum Sepolia",
            "network_id": 11,
            "asset_token_id": 21,
            "symbol": "ETH",
            "decimals": 18,
        }
    ]
    assert calls == {"session": "db-session", "is_testnet": True}


@pytest.mark.asyncio
async def test_wallet_options_exclude_mainnet_configuration() -> None:
    result = await wallets_api.wallet_options(
        None,
        SimpleNamespace(is_testnet=False),
        object(),
    )

    assert result == []


@pytest.mark.asyncio
async def test_wallet_api_creation_selects_new_wallet_and_returns_its_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet = SimpleNamespace(
        id=41,
        user_id=7,
        label="Savings",
        status="active",
        wallet_type="custodial",
        is_selected=True,
        mode=WalletMode.CUSTODIAL,
        network_id=11,
        asset_token_id=21,
        addresses=[
            SimpleNamespace(network_id=11, address="0xnew-wallet-address"),
        ],
    )
    calls: dict[str, object] = {}

    class FakeWalletService:
        def __init__(self, _session, _settings, _adapters) -> None:
            pass

        async def create_wallet(self, _user, **kwargs):
            calls["create_kwargs"] = kwargs
            return wallet

        async def get_wallet(self, wallet_id: int, user_id: int):
            calls["reload"] = (wallet_id, user_id)
            return wallet

    monkeypatch.setattr(wallets_api, "WalletService", FakeWalletService)
    monkeypatch.setattr(wallets_api, "AdapterRegistry", lambda _settings: object())

    result = await wallets_api.create_wallet(
        wallets_api.WalletCreateIn(
            name="Savings",
            network_key="eth_sepolia",
            asset_token_id=21,
            idempotency_key="wallet-create-operation",
        ),
        session=object(),
        settings=object(),
        user=SimpleNamespace(id=7),
    )

    assert calls["create_kwargs"] == {
        "name": "Savings",
        "idempotency_key": "wallet-create-operation",
        "network_key": "eth_sepolia",
        "asset_token_id": 21,
        "select_new": True,
    }
    assert calls["reload"] == (41, 7)
    assert result["id"] == 41
    assert result["is_selected"] is True
    assert result["addresses"] == [
        {"network_id": 11, "address": "0xnew-wallet-address"},
    ]


def _token(
    token_id: int,
    symbol: str,
    kind: AssetKind = AssetKind.NATIVE,
    contract: str | None = None,
    decimals: int = 18,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=token_id,
        symbol=symbol,
        kind=kind,
        contract_address=contract,
        decimals=decimals,
        is_active=True,
        coingecko_id=None,
    )


def _network(
    network_id: int,
    key: str,
    symbol: str,
    token: SimpleNamespace,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=network_id,
        key=key,
        name=key,
        network_family="evm",
        chain_id=network_id + 100,
        native_symbol=symbol,
        is_testnet=True,
        is_active=True,
        tokens=[token],
    )


def test_wallet_routes_omit_tokens_without_a_real_contract() -> None:
    native = _token(1, "ETH")
    unconfigured_token = _token(2, "USDT", AssetKind.ERC20)
    network = _network(10, "ethereum", "ETH", native)
    network.tokens.append(unconfigured_token)
    adapter = MagicMock()
    adapter.get_balance = AsyncMock()
    adapter.get_token_balance = AsyncMock()
    adapter.estimate_fee = AsyncMock()
    adapter.send_transaction = AsyncMock()
    adapter.validate_address = MagicMock(side_effect=lambda address: address)
    adapters = MagicMock()
    adapters.get.return_value = adapter
    settings = SimpleNamespace(
        is_testnet=True,
        rpc_for=MagicMock(return_value="https://test.invalid"),
    )

    routes = available_wallet_routes([network], settings, adapters)

    assert [(route.key, token.symbol) for route, token in routes] == [
        ("ethereum", "ETH")
    ]


@pytest.mark.parametrize(
    ("network_key", "rpc_key", "chain_id", "native_symbol", "token_decimals"),
    [
        ("bsc_mainnet", "bsc", 56, "BNB", 18),
        ("polygon_mainnet", "polygon", 137, "POL", 6),
    ],
)
def test_mainnet_wallet_routes_use_mainnet_rpc_and_configured_asset_identity(
    network_key: str,
    rpc_key: str,
    chain_id: int,
    native_symbol: str,
    token_decimals: int,
) -> None:
    contract = "0x" + "1" * 40
    native = _token(chain_id, native_symbol)
    usdt = _token(
        chain_id + 1,
        "USDT",
        AssetKind.ERC20,
        contract=contract,
        decimals=token_decimals,
    )
    network = SimpleNamespace(
        id=chain_id,
        key=network_key,
        name=network_key,
        network_family="evm",
        chain_id=chain_id,
        native_symbol=native_symbol,
        is_testnet=False,
        is_active=True,
        tokens=[native, usdt],
    )
    adapter = MagicMock()
    adapter.get_balance = AsyncMock()
    adapter.get_token_balance = AsyncMock()
    adapter.estimate_fee = AsyncMock()
    adapter.send_transaction = AsyncMock()
    adapter.validate_address = MagicMock(side_effect=lambda address: address)
    adapters = MagicMock()
    adapters.get.return_value = adapter
    settings = SimpleNamespace(
        is_testnet=False,
        mainnet_rpc_urls_for=MagicMock(
            return_value=("https://rpc.example",)
        ),
        rpc_for=MagicMock(side_effect=AssertionError("testnet RPC used")),
        ethereum_mainnet_usdt_contract="",
        ethereum_mainnet_usdc_contract="",
        bsc_mainnet_usdt_contract=contract if rpc_key == "bsc" else "",
        bsc_mainnet_usdc_contract="",
        polygon_mainnet_usdt_contract=contract if rpc_key == "polygon" else "",
        polygon_mainnet_usdc_contract="",
    )

    routes = available_wallet_routes([network], settings, adapters)

    assert [(route.key, token.symbol) for route, token in routes] == [
        (network_key, native_symbol),
        (network_key, "USDT"),
    ]
    settings.mainnet_rpc_urls_for.assert_called_once_with(rpc_key)
    settings.rpc_for.assert_not_called()
    adapters.get.assert_called_once_with(network_key, chain_id, native_symbol)


def test_tron_mainnet_wallet_routes_remain_hidden_until_registry_ready() -> None:
    network = SimpleNamespace(
        id=91,
        key="tron_mainnet",
        name="TRON Mainnet",
        network_family="tron",
        chain_id=None,
        native_symbol="TRX",
        is_testnet=False,
        is_active=True,
        tokens=[
            _token(91, "TRX", decimals=6),
            _token(
                92,
                "USDT",
                AssetKind.TRC20,
                contract=TRON_MAINNET_USDT_CONTRACT,
                decimals=6,
            ),
            _token(
                93,
                "USDT",
                AssetKind.TRC20,
                contract="TwrongContract",
                decimals=6,
            ),
        ],
    )
    adapter = MagicMock()
    adapter.get_balance = AsyncMock()
    adapter.get_token_balance = AsyncMock()
    adapter.validate_address = MagicMock(side_effect=lambda address: address)
    adapters = MagicMock()
    adapters.get.return_value = adapter
    settings = get_settings().model_copy(
        update={
            "network_mode": "mainnet",
            "tron_mainnet_rpc_url": "https://api.trongrid.io",
            "tron_mainnet_secondary_rpc_url": "https://tron-secondary.example",
        }
    )

    routes = available_wallet_routes([network], settings, adapters)

    assert routes == []
    adapters.get.assert_called_once_with("tron_mainnet", None, "TRX")

    settings.tron_mainnet_secondary_rpc_url = ""
    adapters.get.reset_mock()
    assert available_wallet_routes([network], settings, adapters) == []
    adapters.get.assert_not_called()


def test_wallet_routes_include_shasta_native_trx_but_not_tron_mainnet() -> None:
    native_trx = _token(21, "TRX", decimals=6)
    testnet_trc20_usdt = _token(
        22,
        "USDT",
        AssetKind.TRC20,
        contract="T" + "A" * 33,
        decimals=6,
    )
    shasta = SimpleNamespace(
        id=20,
        key="tron_shasta",
        name="TRON Shasta",
        network_family="tron",
        chain_id=None,
        native_symbol="TRX",
        is_testnet=True,
        is_active=True,
        tokens=[native_trx, testnet_trc20_usdt],
    )
    mainnet = SimpleNamespace(
        **{**vars(shasta), "id": 22, "key": "tron_mainnet", "is_testnet": False}
    )
    adapter = MagicMock()
    adapter.get_balance = AsyncMock()
    adapter.get_token_balance = AsyncMock()
    adapter.estimate_fee = AsyncMock()
    adapter.send_transaction = AsyncMock()
    adapters = MagicMock()
    adapters.get.return_value = adapter
    settings = SimpleNamespace(
        is_testnet=True,
        rpc_for=MagicMock(return_value="https://api.shasta.trongrid.io"),
    )

    routes = available_wallet_routes([shasta, mainnet], settings, adapters)

    assert [(network.key, token.symbol) for network, token in routes] == [
        ("tron_shasta", "TRX"),
        ("tron_shasta", "USDT"),
    ]


@pytest.mark.parametrize(
    ("network_key", "network_id"),
    [("ethereum", 10), ("bsc", 11)],
)
def test_unconfigured_usdt_contract_is_not_a_creatable_wallet_route(
    network_key: str,
    network_id: int,
) -> None:
    token = _token(22, "USDT", AssetKind.ERC20, contract=None)
    native_symbol = "ETH" if network_key == "ethereum" else "BNB"
    network = _network(
        network_id,
        network_key,
        native_symbol,
        _token(network_id + 100, native_symbol),
    )
    network.tokens.append(token)
    adapter = MagicMock()
    adapter.get_balance = AsyncMock()
    adapter.get_token_balance = AsyncMock()
    adapter.estimate_fee = AsyncMock()
    adapter.send_transaction = AsyncMock()
    adapters = MagicMock()
    adapters.get.return_value = adapter
    settings = SimpleNamespace(
        is_testnet=True,
        rpc_for=MagicMock(return_value="https://test.invalid"),
    )

    routes = available_wallet_routes([network], settings, adapters)

    assert all(route_token.id != token.id for _, route_token in routes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_key", "asset_token_id", "network_id", "family"),
    [
        ("ethereum", 1, 10, "evm"),
        ("bsc", 2, 11, "evm"),
        ("solana", 3, 12, "solana"),
        ("tron_shasta", 4, 13, "tron"),
    ],
)
async def test_creation_persists_one_selected_wallet_and_one_address(
    monkeypatch: pytest.MonkeyPatch,
    network_key: str,
    asset_token_id: int,
    network_id: int,
    family: str,
) -> None:
    eth = _token(1, "ETH")
    bnb = _token(2, "BNB")
    sol = _token(3, "SOL")
    trx = _token(4, "TRX", decimals=6)
    tron = SimpleNamespace(
        id=13,
        key="tron_shasta",
        name="TRON Shasta",
        network_family="tron",
        chain_id=None,
        native_symbol="TRX",
        is_testnet=True,
        is_active=True,
        tokens=[trx],
    )
    networks = [
        _network(10, "ethereum", "ETH", eth),
        _network(11, "bsc", "BNB", bnb),
        tron,
        SimpleNamespace(
            id=12,
            key="solana",
            name="Solana",
            network_family="solana",
            chain_id=103,
            native_symbol="SOL",
            is_testnet=True,
            is_active=True,
            tokens=[sol],
        ),
    ]
    adapter = MagicMock()
    adapter.get_balance = AsyncMock()
    adapter.get_token_balance = AsyncMock()
    adapter.estimate_fee = AsyncMock()
    adapter.send_transaction = AsyncMock()
    adapter.validate_address = MagicMock(side_effect=lambda address: address)
    adapters = MagicMock()
    adapters.get.return_value = adapter
    settings = SimpleNamespace(
        custodial_enabled=True,
        is_testnet=True,
        max_wallets_per_user=10,
        wallet_create_cooldown_seconds=0,
        wallet_create_rate_limit=5,
        max_wallet_creations_per_day=20,
        rpc_for=MagicMock(return_value="https://test.invalid"),
    )
    encrypted: list[str] = []

    class TestVault:
        def __init__(self, _settings: object) -> None:
            pass

        def encrypt(self, value: str) -> str:
            encrypted.append(value)
            return f"encrypted:{len(encrypted)}"

    monkeypatch.setattr(wallet_service_module, "KeyVault", TestVault)
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    service = WalletService(session, settings, adapters)
    session.scalar = AsyncMock()
    service.networks.list_active = AsyncMock(return_value=networks)
    service.wallets.get_by_idempotency = AsyncMock(
        side_effect=lambda _key: created[0] if created else None
    )
    service.wallets.count_active_for_user = AsyncMock(return_value=0)
    service.wallets.latest_created_at = AsyncMock(return_value=None)
    service.wallets.count_created_since = AsyncMock(return_value=0)
    service.wallets.list_for_user = AsyncMock(return_value=[])
    created: list[Wallet] = []
    addresses = []
    service.wallets.get_owned = AsyncMock(
        side_effect=lambda wallet_id, _user_id: next(
            wallet for wallet in created if wallet.id == wallet_id
        )
    )

    async def create_wallet_record(wallet: Wallet) -> Wallet:
        wallet.id = 41
        created.append(wallet)
        return wallet

    service.wallets.create = AsyncMock(side_effect=create_wallet_record)
    service.wallets.add_address = AsyncMock(side_effect=lambda address: addresses.append(address))
    service.audit.add = AsyncMock()
    user = User(
        id=7,
        telegram_id=1234,
        username="test",
        language="en",
        status=UserStatus.ACTIVE,
    )
    session.scalar.return_value = user

    wallet = await service.create_wallet(
        user,
        name=f"Personal {network_key}",
        idempotency_key="wallet-operation-1",
        network_key=network_key,
        asset_token_id=asset_token_id,
        select_new=True,
    )
    replay = await service.create_wallet(
        user,
        name=f"Personal {network_key}",
        idempotency_key="wallet-operation-1",
        network_key=network_key,
        asset_token_id=asset_token_id,
        select_new=True,
    )

    assert replay is wallet
    assert wallet.network_id == network_id
    assert wallet.asset_token_id == asset_token_id
    assert (wallet.encrypted_private_key is not None) == (family == "evm")
    assert (wallet.encrypted_solana_key is not None) == (family == "solana")
    assert (wallet.encrypted_tron_key is not None) == (family == "tron")
    assert len(created) == 1
    assert len(addresses) == 1
    assert addresses[0].wallet_id == wallet.id
    assert addresses[0].network_id == network_id
    assert addresses[0].deposit_scan_state == (
        "pending_bootstrap" if family == "evm" else "backfill_required"
    )
    assert len(encrypted) == 1


@pytest.mark.asyncio
async def test_two_same_network_wallets_keep_independent_addresses_and_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network = SimpleNamespace(
        id=20,
        key="tron_shasta",
        name="TRON Shasta",
        network_family="tron",
        chain_id=None,
        native_symbol="TRX",
        is_testnet=True,
        is_active=True,
        tokens=[
            _token(21, "TRX", decimals=6),
            _token(
                22,
                "USDT",
                AssetKind.TRC20,
                contract="T" + "A" * 33,
                decimals=6,
            ),
        ],
    )
    adapter = MagicMock()
    adapter.get_balance = AsyncMock()
    adapter.estimate_fee = AsyncMock()
    adapter.send_transaction = AsyncMock()
    adapters = MagicMock()
    adapters.get.return_value = adapter
    settings = SimpleNamespace(
        custodial_enabled=True,
        is_testnet=True,
        max_wallets_per_user=10,
        wallet_create_cooldown_seconds=0,
        wallet_create_rate_limit=5,
        max_wallet_creations_per_day=20,
        rpc_for=MagicMock(return_value="https://test.invalid"),
    )
    keypairs = iter(
        [
            ("personal-private", "T" + "A" * 33),
            ("business-private", "T" + "B" * 33),
        ]
    )
    address_by_key = {
        "personal-private": "T" + "A" * 33,
        "business-private": "T" + "B" * 33,
    }
    monkeypatch.setattr(
        wallet_service_module,
        "generate_tron_keypair",
        lambda: next(keypairs),
    )
    monkeypatch.setattr(
        wallet_service_module,
        "tron_address_from_private_key",
        lambda private_key: address_by_key[private_key],
    )
    monkeypatch.setattr(
        wallet_service_module,
        "validate_tron_address",
        lambda address: address,
    )
    monkeypatch.setattr(
        wallet_service_module,
        "KeyVault",
        lambda _settings: SimpleNamespace(encrypt=lambda key: f"encrypted:{key}"),
    )

    user = User(
        id=7,
        telegram_id=1234,
        username="test",
        language="en",
        status=UserStatus.ACTIVE,
    )
    session = MagicMock()
    session.scalar = AsyncMock(return_value=user)
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    service = WalletService(session, settings, adapters)
    service.networks.list_active = AsyncMock(return_value=[network])
    wallets: list[Wallet] = []
    addresses = []
    idempotency: dict[str, Wallet] = {}
    service.wallets.get_by_idempotency = AsyncMock(
        side_effect=lambda key: idempotency.get(key)
    )
    service.wallets.count_active_for_user = AsyncMock(
        side_effect=lambda _user_id: len(wallets)
    )
    service.wallets.latest_created_at = AsyncMock(return_value=None)
    service.wallets.count_created_since = AsyncMock(return_value=0)
    service.wallets.list_for_user = AsyncMock(side_effect=lambda _user_id: wallets[:])

    async def create_wallet_record(wallet: Wallet) -> Wallet:
        wallet.id = len(wallets) + 1
        wallets.append(wallet)
        if wallet.creation_idempotency_key:
            idempotency[wallet.creation_idempotency_key] = wallet
        return wallet

    async def add_address(address) -> None:
        addresses.append(address)
        wallets[address.wallet_id - 1].addresses.append(address)

    service.wallets.create = AsyncMock(side_effect=create_wallet_record)
    service.wallets.add_address = AsyncMock(side_effect=add_address)
    service.wallets.get_owned = AsyncMock(
        side_effect=lambda wallet_id, user_id: (
            wallets[wallet_id - 1]
            if 1 <= wallet_id <= len(wallets)
            and wallets[wallet_id - 1].user_id == user_id
            else None
        )
    )
    service.audit.add = AsyncMock()

    personal = await service.create_wallet(
        user,
        name="Personal",
        idempotency_key="personal-request",
        network_key="tron_shasta",
        asset_token_id=22,
        select_new=True,
    )
    personal_snapshot = (
        personal.label,
        personal.network_id,
        personal.asset_token_id,
        personal.addresses[0].address,
        personal.encrypted_tron_key,
    )
    business = await service.create_wallet(
        user,
        name="Business",
        idempotency_key="business-request",
        network_key="tron_shasta",
        asset_token_id=22,
        select_new=True,
    )
    business_snapshot = (
        business.label,
        business.network_id,
        business.asset_token_id,
        business.addresses[0].address,
        business.encrypted_tron_key,
    )
    replay = await service.create_wallet(
        user,
        name="Business",
        idempotency_key="business-request",
        network_key="tron_shasta",
        asset_token_id=22,
        select_new=True,
    )

    assert replay is business
    assert len(wallets) == 2
    assert len(addresses) == 2
    assert personal.network_id == business.network_id == 20
    assert personal.asset_token_id == business.asset_token_id == 22
    assert personal.addresses[0].address != business.addresses[0].address
    assert personal.is_selected is False
    assert business.is_selected is True
    assert (
        personal.label,
        personal.network_id,
        personal.asset_token_id,
        personal.addresses[0].address,
        personal.encrypted_tron_key,
    ) == personal_snapshot

    await service.select_wallet(personal.id, user.id)
    assert personal.is_selected is True
    assert business.is_selected is False
    assert (
        personal.label,
        personal.network_id,
        personal.asset_token_id,
        personal.addresses[0].address,
        personal.encrypted_tron_key,
    ) == personal_snapshot
    assert business.label == "Business"
    assert business.addresses[0].address == "T" + "B" * 33

    await service.select_wallet(business.id, user.id)
    assert personal.is_selected is False
    assert business.is_selected is True
    assert (
        business.label,
        business.network_id,
        business.asset_token_id,
        business.addresses[0].address,
        business.encrypted_tron_key,
    ) == business_snapshot


def test_scoped_wallet_rejects_another_asset_or_network() -> None:
    wallet = SimpleNamespace(network_id=10, asset_token_id=1)

    WalletService.validate_wallet_route(wallet, network_id=10, asset_token_id=1)
    with pytest.raises(ValueError, match="another asset or network"):
        WalletService.validate_wallet_route(wallet, network_id=11, asset_token_id=1)
    with pytest.raises(ValueError, match="another asset or network"):
        WalletService.validate_wallet_route(wallet, network_id=10, asset_token_id=2)


@pytest.mark.asyncio
async def test_ensure_user_wallet_never_provisions_a_default_wallet() -> None:
    service = WalletService(
        MagicMock(),
        SimpleNamespace(custodial_enabled=True),
        MagicMock(),
    )
    user = SimpleNamespace(id=7)
    service.wallets.get_active_for_user = AsyncMock(return_value=None)
    service.create_wallet = AsyncMock()

    with pytest.raises(LookupError, match="Create and select a wallet"):
        await service.ensure_user_wallet(user)

    service.create_wallet.assert_not_awaited()


@pytest.mark.asyncio
async def test_wallet_creation_rechecks_locked_user_status() -> None:
    active_user = User(
        id=7,
        telegram_id=1234,
        username="test",
        language="en",
        status=UserStatus.ACTIVE,
    )
    blocked_user = User(
        id=7,
        telegram_id=1234,
        username="test",
        language="en",
        status=UserStatus.BLOCKED,
    )
    session = MagicMock()
    session.scalar = AsyncMock(return_value=blocked_user)
    service = WalletService(
        session,
        SimpleNamespace(custodial_enabled=True),
        MagicMock(),
    )
    service.wallets.count_active_for_user = AsyncMock()

    with pytest.raises(PermissionError, match="Account is blocked"):
        await service.create_wallet(active_user, name="Wallet")

    service.wallets.count_active_for_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_watch_only_import_returns_new_wallet_when_another_is_selected() -> None:
    user = User(
        id=7,
        telegram_id=1234,
        username="test",
        language="en",
        status=UserStatus.ACTIVE,
    )
    network = _network(10, "ethereum", "ETH", _token(1, "ETH"))
    adapter = MagicMock()
    adapter.validate_address.return_value = "0xcanonical"
    adapters = MagicMock()
    adapters.get.return_value = adapter
    session = MagicMock()
    session.scalar = AsyncMock(return_value=user)
    session.commit = AsyncMock()
    service = WalletService(
        session,
        SimpleNamespace(is_testnet=True),
        adapters,
    )
    service.networks.get_by_key = AsyncMock(return_value=network)
    service.wallets.count_active_for_user = AsyncMock(return_value=1)
    service.wallets.create = AsyncMock(
        side_effect=lambda wallet: setattr(wallet, "id", 42)
    )
    service.wallets.add_address = AsyncMock()
    service.audit.add = AsyncMock()
    service.wallets.get_owned = AsyncMock()
    existing_selected = Wallet(
        user_id=user.id,
        mode=WalletMode.CUSTODIAL,
        label="existing",
        status="active",
        wallet_type="custodial",
        is_selected=True,
        is_active=True,
    )
    service.wallets.get_active_for_user = AsyncMock(return_value=existing_selected)

    async def reload_imported_wallet(wallet_id: int, owner_id: int) -> Wallet:
        assert wallet_id == 42
        assert owner_id == user.id
        return created_wallet

    created_wallet = Wallet(
        id=42,
        user_id=user.id,
        mode=WalletMode.WATCH_ONLY,
        label="watch",
        status="active",
        wallet_type="watch_only",
        is_selected=False,
        is_active=True,
    )
    service.wallets.get_owned.side_effect = reload_imported_wallet

    imported = await service.import_watch_only(user, "0xinput", "ethereum")

    assert imported.id == 42
    assert imported.wallet_type == "watch_only"
    assert not imported.is_selected
    service.wallets.get_active_for_user.assert_not_awaited()
    service.wallets.get_owned.assert_awaited_once_with(42, user.id)
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_watch_only_import_rejects_mainnet_network() -> None:
    user = User(
        id=7,
        telegram_id=1234,
        username="test",
        language="en",
        status=UserStatus.ACTIVE,
    )
    mainnet = SimpleNamespace(
        id=10,
        key="ethereum",
        chain_id=1,
        native_symbol="ETH",
        is_active=True,
        is_testnet=False,
    )
    adapters = MagicMock()
    session = MagicMock()
    session.scalar = AsyncMock(return_value=user)
    session.commit = AsyncMock()
    service = WalletService(
        session,
        SimpleNamespace(is_testnet=True),
        adapters,
    )
    service.networks.get_by_key = AsyncMock(return_value=mainnet)

    with pytest.raises(ValueError, match="Network is unavailable"):
        await service.import_watch_only(user, "0xinput", "ethereum")

    adapters.get.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_route_wallet_lookup_respects_scoped_identity_and_legacy_addresses() -> None:
    service = WalletService(MagicMock(), MagicMock(), MagicMock())
    scoped = SimpleNamespace(
        id=1,
        network_id=10,
        asset_token_id=101,
        is_selected=True,
        addresses=[],
    )
    legacy = SimpleNamespace(
        id=2,
        network_id=None,
        asset_token_id=None,
        is_selected=False,
        addresses=[SimpleNamespace(network_id=11, address="0xlegacy")],
    )
    service.wallets.list_for_user = AsyncMock(return_value=[scoped, legacy])
    service.wallets.get_active_for_user = AsyncMock(
        side_effect=[scoped, legacy, scoped]
    )

    assert (await service.require_wallet_for_route(
        7,
        network_id=10,
        asset_token_id=101,
    )) is scoped
    assert (await service.require_wallet_for_route(
        7,
        network_id=11,
        asset_token_id=202,
    )) is legacy
    with pytest.raises(LookupError, match="No wallet is available"):
        await service.require_wallet_for_route(
            7,
            network_id=12,
            asset_token_id=303,
        )

    service.wallets.get_active_for_user = AsyncMock(return_value=scoped)
    with pytest.raises(LookupError, match="Select a wallet"):
        await service.require_wallet_for_route(
            7,
            network_id=11,
            asset_token_id=202,
        )


@pytest.mark.asyncio
async def test_check_creation_rejects_wallet_for_another_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import financial_execution

    monkeypatch.setattr(
        financial_execution,
        "assert_financial_execution_allowed",
        lambda *_: None,
    )
    session = MagicMock()
    session.add = MagicMock()
    session.commit = AsyncMock()
    wallets = WalletService(
        session,
        SimpleNamespace(custodial_enabled=True),
        MagicMock(),
    )
    balances = MagicMock()
    balances.get_wallet_balances = AsyncMock()
    service = CheckService(
        session,
        SimpleNamespace(),
        wallets,
        balances,
        MagicMock(),
    )
    service.networks.get_by_key = AsyncMock(return_value=SimpleNamespace(id=11))
    service.networks.get_token = AsyncMock(return_value=SimpleNamespace(id=202))
    user = SimpleNamespace(id=7)
    wallet = SimpleNamespace(
        id=1,
        user_id=7,
        network_id=10,
        asset_token_id=101,
        mode=WalletMode.CUSTODIAL,
        is_active=True,
        status="active",
    )

    with pytest.raises(ValueError, match="another asset or network"):
        await service.create(
            user=user,
            wallet=wallet,
            network_key="bsc",
            symbol="BNB",
            amount=Decimal("1"),
        )

    balances.get_wallet_balances.assert_not_awaited()
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_wallet_rename_preserves_network_asset_and_address() -> None:
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    service = WalletService(session, MagicMock(), MagicMock())
    wallet = SimpleNamespace(
        id=4,
        user_id=7,
        label="Before",
        network_id=10,
        asset_token_id=1,
        addresses=[SimpleNamespace(network_id=10, address="0xkept")],
    )
    service.wallets.get_owned = AsyncMock(return_value=wallet)
    service.wallets.list_for_user = AsyncMock(return_value=[wallet])

    renamed = await service.rename_wallet(4, 7, "After")

    assert renamed.label == "After"
    assert renamed.network_id == 10
    assert renamed.asset_token_id == 1
    assert renamed.addresses[0].address == "0xkept"


@pytest.mark.asyncio
async def test_wallet_list_does_not_create_wallets() -> None:
    from app.bot.handlers import menu

    callback = MagicMock()
    settings = SimpleNamespace()
    session = MagicMock()
    wallet_service = MagicMock()
    wallet_service.list_wallets = AsyncMock(return_value=[])
    wallet_service.create_wallet = AsyncMock()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(menu, "_safe_edit", AsyncMock())
    try:
        await menu._render_wallets(callback, session, settings, wallet_service, 7)
    finally:
        monkeypatch.undo()

    wallet_service.list_wallets.assert_awaited_once_with(7)
    wallet_service.create_wallet.assert_not_awaited()


@pytest.mark.asyncio
async def test_wallet_confirmation_creates_exact_fsm_selection_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.bot.handlers import menu
    from app.core.config import Settings

    user = SimpleNamespace(id=7, telegram_id=1234)
    wallet = SimpleNamespace(id=41, label="Personal ETH")
    network = SimpleNamespace(
        id=10,
        key="ethereum",
        name="Ethereum Sepolia",
        is_testnet=True,
    )
    callback = MagicMock(
        from_user=SimpleNamespace(id=1234),
        message=MagicMock(),
    )
    callback.message.answer = AsyncMock()
    callback.answer = AsyncMock()
    state = MagicMock()
    state.get_state = AsyncMock(return_value=menu.WalletCreateStates.confirming.state)
    state.get_data = AsyncMock(
        return_value={
            "return_to_receive": False,
            "idempotency_key": "telegram-wallet:1234:operation",
            "network_key": "ethereum",
            "asset_token_id": 1,
            "asset_symbol": "ETH",
            "wallet_name": "Personal ETH",
        }
    )
    state.clear = AsyncMock()
    wallet_service = MagicMock()
    wallet_service.create_wallet = AsyncMock(return_value=wallet)
    wallet_service.get_wallet = AsyncMock(return_value=wallet)
    wallet_service.address_for_network = MagicMock(return_value="0xselected")
    monkeypatch.setattr(
        menu.UserRepository,
        "get_by_telegram_id",
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(
        menu.NetworkRepository,
        "get_by_key",
        AsyncMock(return_value=network),
    )
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="testnet",
    )

    await menu.wallet_create_confirm(
        callback,
        state,
        MagicMock(),
        settings,
        wallet_service,
    )
    state.get_state.return_value = None
    await menu.wallet_create_confirm(
        callback,
        state,
        MagicMock(),
        settings,
        wallet_service,
    )

    wallet_service.create_wallet.assert_awaited_once_with(
        user,
        name="Personal ETH",
        idempotency_key="telegram-wallet:1234:operation",
        network_key="ethereum",
        asset_token_id=1,
        select_new=True,
    )
    state.clear.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_wallet_creation_only_clears_fsm() -> None:
    from app.bot.handlers import menu

    callback = MagicMock(
        data="wallet:create:cancel",
        from_user=SimpleNamespace(id=1234),
        message=MagicMock(),
    )
    callback.message.answer = AsyncMock()
    callback.answer = AsyncMock()
    state = MagicMock()
    state.get_data = AsyncMock(return_value={"return_to_receive": False})
    state.clear = AsyncMock()

    await menu.wallet_create_cancel(callback, state)

    state.clear.assert_awaited_once()
    callback.message.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_balance_lookup_only_queries_the_wallets_selected_asset_and_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eth = _token(1, "ETH")
    other_token = _token(2, "USDT", AssetKind.ERC20, "0x" + "1" * 40)
    selected_network = _network(10, "ethereum", "ETH", eth)
    selected_network.tokens.append(other_token)
    other_network = _network(11, "bsc", "BNB", _token(3, "BNB"))
    monkeypatch.setattr(
        "app.services.balance_service.NetworkRepository.list_active",
        AsyncMock(return_value=[selected_network, other_network]),
    )
    session = MagicMock()
    session.scalars = AsyncMock(return_value=[selected_network])
    service = BalanceService(
        session,
        SimpleNamespace(is_testnet=True, balance_cache_ttl_seconds=120),
        MagicMock(),
        MagicMock(get_usd_prices=AsyncMock(return_value={})),
        MagicMock(),
    )
    service._amount = AsyncMock(return_value=Decimal("2"))
    wallet = SimpleNamespace(
        network_id=10,
        asset_token_id=1,
        addresses=[SimpleNamespace(network_id=10, address="0xwallet")],
    )

    result = await service.get_wallet_balances(wallet)

    assert [(line.network_key, line.symbol) for line in result] == [("ethereum", "ETH")]
    service._amount.assert_awaited_once()


def test_wallet_scope_migration_is_additive_and_keeps_legacy_wallets_nullable() -> None:
    migration_path = ROOT / "alembic" / "versions" / "0053_scoped_wallet_creation.py"
    migration = migration_path.read_text(encoding="utf-8")
    upgrade = migration.split("def downgrade()", 1)[0]

    assert 'down_revision = "0052_fee_payout_policy_alignment"' in migration
    assert 'sa.Column("network_id", sa.Integer(), nullable=True)' in upgrade
    assert 'sa.Column("asset_token_id", sa.Integer(), nullable=True)' in upgrade
    assert "ck_wallet_asset_network_pair" in upgrade
    assert "fk_wallet_asset_network" in upgrade
    assert "DROP TABLE" not in upgrade.upper()
