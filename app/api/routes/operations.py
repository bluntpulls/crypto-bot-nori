from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.dependencies.auth import require_operator_auth
from app.blockchain.services.registry import AdapterRegistry
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.redis import get_redis
from app.database.enums import UserStatus
from app.database.models import SupportedNetwork, Wallet, WalletAddress
from app.database.session import SessionLocal
from app.services.operational_monitoring import build_operational_health_report

logger = get_logger(__name__)

router = APIRouter(
    prefix="/admin/operations",
    tags=["admin-operations"],
    dependencies=[Depends(require_operator_auth)],
)


@router.get("/health")
async def operations_health() -> dict[str, object]:
    settings = get_settings()

    async def ping_redis() -> object:
        return await (await get_redis()).ping()

    return await build_operational_health_report(
        settings,
        SessionLocal,
        redis_ping=ping_redis,
    )


@router.get("/deposit-backfills")
async def list_deposit_backfills(
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict[str, object]]:
    async with SessionLocal() as session:
        rows = await session.execute(
            select(
                WalletAddress.id,
                SupportedNetwork.key,
                WalletAddress.deposit_scan_state,
                WalletAddress.last_scanned_block,
                WalletAddress.created_at,
            )
            .join(
                SupportedNetwork,
                SupportedNetwork.id == WalletAddress.network_id,
            )
            .where(
                SupportedNetwork.is_testnet.is_(True),
                WalletAddress.deposit_scan_state.in_(
                    ("backfill_required", "bootstrapping")
                ),
            )
            .order_by(WalletAddress.id)
            .limit(limit)
        )
    return [
        {
            "address_id": address_id,
            "network": network_key,
            "scan_state": scan_state,
            "last_scanned_block": last_scanned_block,
            "created_at": created_at.isoformat(),
        }
        for (
            address_id,
            network_key,
            scan_state,
            last_scanned_block,
            created_at,
        ) in rows
    ]


@router.post("/deposit-backfills/{wallet_address_id}", status_code=202)
async def start_deposit_backfill(wallet_address_id: int) -> dict[str, object]:
    settings = get_settings()
    if settings.network_mode != "testnet":
        raise HTTPException(
            status_code=409,
            detail="Deposit backfill is available only in testnet mode",
        )

    async with SessionLocal() as session:
        async with session.begin():
            address = await session.scalar(
                select(WalletAddress)
                .options(
                    selectinload(WalletAddress.network),
                    selectinload(WalletAddress.wallet).selectinload(Wallet.user),
                )
                .where(WalletAddress.id == wallet_address_id)
                .with_for_update()
            )
            if address is None:
                raise HTTPException(status_code=404, detail="Wallet address not found")
            network = address.network
            if not network.is_active or not network.is_testnet:
                raise HTTPException(
                    status_code=409,
                    detail="Backfill requires an active testnet network",
                )
            wallet = address.wallet
            if (
                not wallet.is_active
                or wallet.status != "active"
                or wallet.user.status != UserStatus.ACTIVE
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Backfill requires an active wallet and user",
                )
            if wallet.network_id is not None and wallet.network_id != network.id:
                raise HTTPException(
                    status_code=409,
                    detail="Wallet network does not match the address network",
                )
            if address.deposit_scan_state not in {
                "backfill_required",
                "bootstrapping",
            }:
                raise HTTPException(
                    status_code=409,
                    detail="Address is not awaiting an explicit backfill",
                )
            if network.network_family not in {"evm", "solana", "tron"}:
                raise HTTPException(
                    status_code=409,
                    detail="Network family is not supported by the deposit watcher",
                )
            try:
                adapter = AdapterRegistry(settings).get(
                    network.key,
                    network.chain_id,
                    network.native_symbol,
                )
            except (KeyError, ValueError) as exc:
                raise HTTPException(
                    status_code=409,
                    detail="No approved testnet RPC is configured for this network",
                ) from exc
            validate_address = getattr(adapter, "validate_address", None)
            if not callable(validate_address):
                raise HTTPException(
                    status_code=409,
                    detail="Configured adapter cannot validate wallet addresses",
                )
            try:
                validate_address(address.address)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail="Wallet address is invalid for its configured network",
                ) from exc
            if address.deposit_scan_state == "bootstrapping":
                return {
                    "address_id": address.id,
                    "network": network.key,
                    "scan_state": address.deposit_scan_state,
                    "last_scanned_block": address.last_scanned_block,
                    "started": False,
                }

            address.last_scanned_block = 0
            address.deposit_scan_state = "bootstrapping"
            await session.flush()
            result = {
                "address_id": address.id,
                "network": network.key,
                "scan_state": address.deposit_scan_state,
                "last_scanned_block": address.last_scanned_block,
                "started": True,
            }

    logger.info(
        "deposit_scan_backfill_started",
        address_id=wallet_address_id,
        network=result["network"],
        start_block=1,
    )
    return result
