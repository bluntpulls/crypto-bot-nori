"""Background deposit and confirmation watcher."""

from __future__ import annotations

from decimal import Decimal

from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.redis import get_redis
from app.database.enums import AssetKind, TxDirection, TxStatus
from app.database.models import Deposit, SupportedNetwork, SupportedToken, Transaction, User, WalletAddress
from app.database.repositories import TransactionRepository
from app.database.session import SessionLocal
from app.services.notification_service import NotificationService
from app.services.price_service import PriceService

logger = get_logger(__name__)


class WatcherService:
    def __init__(self, settings: Settings, adapters: AdapterRegistry, bot: Bot) -> None:
        self.settings = settings
        self.adapters = adapters
        self.notify = NotificationService(bot, settings)

    async def run_once(self) -> None:
        async with SessionLocal() as session:
            addresses = list(
                await session.scalars(
                    select(WalletAddress).options(
                        selectinload(WalletAddress.network),
                        selectinload(WalletAddress.wallet),
                    )
                )
            )
            for address in addresses:
                try:
                    await self._scan_address(session, address)
                except Exception as exc:
                    logger.warning("scan_failed", address_id=address.id, error=str(exc))
            await self._update_pending(session)
            await session.commit()

    async def _scan_address(self, session: AsyncSession, wa: WalletAddress) -> None:
        network = wa.network
        adapter = self.adapters.get(network.key, network.chain_id, network.native_symbol)
        latest = await adapter.get_latest_block()
        from_block = wa.last_scanned_block or max(latest - 30, 0)
        if from_block >= latest:
            return

        natives = await adapter.get_native_incoming(wa.address, from_block + 1, latest)
        native_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.kind == AssetKind.NATIVE,
            )
        )
        txs = TransactionRepository(session)
        for item in natives:
            if await txs.get_by_hash(network.id, item["tx_hash"]):
                continue
            amount = Decimal(item["value_wei"]) / Decimal(
                10 ** (9 if network.key == "solana" else 18)
            )
            await self._record_deposit(
                session,
                wa,
                tx_hash=item["tx_hash"],
                amount=amount,
                symbol=network.native_symbol,
                token_id=native_token.id if native_token else None,
                from_address=item.get("from"),
                block_number=item["block_number"],
            )

        tokens = list(
            await session.scalars(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.kind == AssetKind.ERC20,
                    SupportedToken.is_active.is_(True),
                )
            )
        )
        for token in tokens:
            if not token.contract_address:
                continue
            transfers = await adapter.get_token_transfers(
                wa.address, token.contract_address, from_block + 1, latest
            )
            for item in transfers:
                if await txs.get_by_hash(network.id, item["tx_hash"]):
                    continue
                amount = Decimal(item["value"]) / Decimal(10**token.decimals)
                await self._record_deposit(
                    session,
                    wa,
                    tx_hash=item["tx_hash"],
                    amount=amount,
                    symbol=token.symbol,
                    token_id=token.id,
                    from_address=item.get("from"),
                    block_number=item["block_number"],
                )

        wa.last_scanned_block = latest

    async def _record_deposit(
        self,
        session: AsyncSession,
        wa: WalletAddress,
        *,
        tx_hash: str,
        amount: Decimal,
        symbol: str,
        token_id: int | None,
        from_address: str | None,
        block_number: int,
    ) -> None:
        wallet = wa.wallet
        tx = Transaction(
            user_id=wallet.user_id,
            wallet_id=wallet.id,
            network_id=wa.network_id,
            token_id=token_id,
            direction=TxDirection.DEPOSIT,
            status=TxStatus.CONFIRMING,
            amount=amount,
            asset_symbol=symbol,
            from_address=from_address,
            to_address=wa.address,
            tx_hash=tx_hash,
            block_number=block_number,
            confirmations=0,
        )
        session.add(tx)
        await session.flush()
        session.add(Deposit(transaction_id=tx.id, notified=False))
        logger.info("deposit_detected", tx_hash=tx_hash, symbol=symbol, amount=str(amount))

    async def _update_pending(self, session: AsyncSession) -> None:
        pending = list(
            await session.scalars(
                select(Transaction).where(
                    Transaction.status.in_([TxStatus.PENDING, TxStatus.CONFIRMING]),
                    Transaction.tx_hash.is_not(None),
                )
            )
        )
        for tx in pending:
            network = await session.get(SupportedNetwork, tx.network_id)
            if network is None or not tx.tx_hash:
                continue
            adapter = self.adapters.get(network.key, network.chain_id, network.native_symbol)
            info = await adapter.get_transaction(tx.tx_hash)
            if info is None:
                continue
            tx.confirmations = info.confirmations
            tx.block_number = info.block_number
            if info.status == "failed":
                tx.status = TxStatus.FAILED
            elif info.status == "success" and info.confirmations >= network.confirmations:
                tx.status = TxStatus.CONFIRMED
            elif info.status == "success":
                tx.status = TxStatus.CONFIRMING
            else:
                tx.status = TxStatus.PENDING

            deposit = await session.scalar(select(Deposit).where(Deposit.transaction_id == tx.id))
            if (
                deposit
                and not deposit.notified
                and tx.status in {TxStatus.CONFIRMING, TxStatus.CONFIRMED}
                and tx.direction == TxDirection.DEPOSIT
            ):
                user = await session.get(User, tx.user_id)
                if user:
                    fiat_usd, fiat_uah = await self._fiat_values(session, tx)
                    await self.notify.notify_deposit(
                        user.telegram_id,
                        amount=Decimal(tx.amount),
                        symbol=tx.asset_symbol,
                        network_name=network.name,
                        tx_hash=tx.tx_hash,
                        explorer_base=network.explorer_url,
                        fiat_usd=fiat_usd,
                        fiat_uah=fiat_uah,
                    )
                    deposit.notified = True

    async def _fiat_values(
        self, session: AsyncSession, tx: Transaction
    ) -> tuple[Decimal | None, Decimal | None]:
        token = await session.get(SupportedToken, tx.token_id) if tx.token_id else None
        cg_id = token.coingecko_id if token else None
        if not cg_id:
            # native fallback by symbol
            native_map = {
                "ETH": "ethereum",
                "BNB": "binancecoin",
                "POL": "matic-network",
                "USDT": "tether",
                "USDC": "usd-coin",
            }
            cg_id = native_map.get(tx.asset_symbol.upper())
        if not cg_id:
            return None, None
        try:
            redis = await get_redis()
            prices = PriceService(self.settings, redis)
            # extend price service for multi-currency via direct fetch
            usd_map = await prices.get_usd_prices([cg_id])
            usd_price = usd_map.get(cg_id)
            uah_price = await self._uah_price(prices, cg_id)
            amount = Decimal(tx.amount)
            fiat_usd = (amount * usd_price).quantize(Decimal("0.01")) if usd_price else None
            fiat_uah = (amount * uah_price).quantize(Decimal("0.01")) if uah_price else None
            return fiat_usd, fiat_uah
        except Exception:
            return None, None

    async def _uah_price(self, prices: PriceService, cg_id: str) -> Decimal | None:
        cached = await prices.redis.get(f"price_uah:{cg_id}")
        if cached is not None:
            return Decimal(cached)
        import httpx

        url = f"{self.settings.price_api_url.rstrip('/')}/simple/price"
        params = {"ids": cg_id, "vs_currencies": "uah"}
        headers = {}
        if self.settings.price_api_key:
            headers["x-cg-pro-api-key"] = self.settings.price_api_key
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.get(url, params=params, headers=headers)
                response.raise_for_status()
                payload = response.json()
            value = payload.get(cg_id, {}).get("uah")
            if value is None:
                return None
            decimal_value = Decimal(str(value))
            await prices.redis.setex(f"price_uah:{cg_id}", 60, str(decimal_value))
            return decimal_value
        except Exception:
            return None
