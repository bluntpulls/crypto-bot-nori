from __future__ import annotations

import asyncio
import hashlib
import os
from uuid import uuid4

import asyncpg
import pytest
import rlp
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.mock_treasury_signers import (
    MockEvmSecp256k1Signer,
    MockSolanaEd25519Signer,
)
from app.core.treasury_crypto import (
    SEPOLIA_CHAIN_ID,
    CanonicalSigningField,
    EvmTreasuryTransaction,
    TlvType,
    canonical_signing_fingerprint,
)
from app.services.mock_treasury_signing_pipeline import (
    MockTreasurySigningPipeline,
)

DATABASE_URL = os.environ.get("STAGE_2_6_3_TEST_DATABASE_URL", "")


async def _connect() -> asyncpg.Connection:
    parsed = make_url(DATABASE_URL)
    if (
        parsed.drivername not in {"postgresql", "postgresql+asyncpg"}
        or parsed.host not in {"127.0.0.1", "localhost"}
        or not parsed.database
        or not parsed.database.startswith("stage263_test_")
    ):
        pytest.fail("Refusing to use a non-local or non-stage263_test PostgreSQL database")
    dsn = parsed.set(drivername="postgresql").render_as_string(hide_password=False)
    return await asyncpg.connect(dsn)


@pytest.mark.asyncio
async def test_mock_evm_provider_formats_and_verifies() -> None:
    provider = MockEvmSecp256k1Signer("0x" + "1" * 64)
    digest = hashlib.sha256(b"mock-evm-payload").digest()
    signature = await provider.sign(digest)
    assert signature.signature_format == "raw-rsv-65"
    assert len(signature.signature) == 65
    assert len(signature.public_key) == 64
    assert provider.verify(digest, signature).lower() == provider.address.lower()
    malformed = type(signature)(
        signature=b"\x00" * 65,
        signature_format=signature.signature_format,
        public_key=signature.public_key,
        public_key_fingerprint=signature.public_key_fingerprint,
    )
    with pytest.raises(ValueError):
        provider.verify(digest, malformed)


@pytest.mark.asyncio
async def test_mock_solana_provider_formats_and_verifies() -> None:
    provider = MockSolanaEd25519Signer(bytes([2]) * 32)
    payload = b"mock-solana-message"
    signature = await provider.sign(payload)
    assert signature.signature_format == "raw-ed25519-64"
    assert len(signature.signature) == 64
    assert len(signature.public_key) == 32
    provider.verify(payload, signature)
    malformed = type(signature)(
        signature=b"\x00" * 64,
        signature_format=signature.signature_format,
        public_key=signature.public_key,
        public_key_fingerprint=signature.public_key_fingerprint,
    )
    with pytest.raises(ValueError):
        provider.verify(payload, malformed)


@pytest.mark.asyncio
async def test_mock_provider_timeout_is_not_success() -> None:
    class TimeoutProvider:
        provider_type = "mock_evm"

        async def sign(self, payload: bytes) -> object:
            del payload
            await asyncio.sleep(1)
            return object()

    provider = TimeoutProvider()
    async def sign() -> None:
        await asyncio.wait_for(provider.sign(b"x"), timeout=0.01)

    with pytest.raises(TimeoutError):
        await sign()


@pytest.mark.skipif(
    not DATABASE_URL,
    reason="Set STAGE_2_6_3_TEST_DATABASE_URL to isolated PostgreSQL",
)
@pytest.mark.asyncio
async def test_complete_mock_evm_pipeline_persists_verified_signature() -> None:
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    connection = await _connect()
    try:
        network_id = await connection.fetchval(
            "SELECT id FROM supported_networks WHERE key='ethereum'"
        )
        if network_id is None:
            network_id = await connection.fetchval(
                """
                INSERT INTO supported_networks
                    (key,name,network_family,chain_id,is_testnet,native_symbol,
                     explorer_url,is_active,confirmations)
                VALUES ('ethereum','Ethereum Sepolia','evm',11155111,TRUE,'ETH',
                        'https://sepolia.etherscan.io',TRUE,12)
                RETURNING id
                """
            )
        token_id = await connection.fetchval(
            "SELECT id FROM supported_tokens WHERE network_id=$1 AND symbol='USDT'",
            network_id,
        )
        if token_id is None:
            token_id = await connection.fetchval(
                """
                INSERT INTO supported_tokens
                    (network_id,symbol,name,kind,decimals,is_active)
                VALUES ($1,'USDT','Tether USD','erc20',6,TRUE)
                RETURNING id
                """,
                network_id,
            )
        async with connection.transaction():
            account_id = await connection.fetchval(
                """
                SELECT id FROM financial_accounts
                WHERE account_type='treasury' AND network_id=$1 AND asset_token_id=$2
                """,
                network_id,
                token_id,
            )
            if account_id is None:
                account_id = await connection.fetchval(
                    """
                    INSERT INTO financial_accounts
                        (id,account_type,wallet_id,network_id,asset_token_id)
                    VALUES ($1,'treasury',NULL,$2,$3)
                    RETURNING id
                    """,
                    uuid4(),
                    network_id,
                    token_id,
                )
            treasury_id = await connection.fetchval(
                "SELECT id FROM treasury_accounts WHERE network_id=$1 AND asset_token_id=$2",
                network_id,
                token_id,
            )
            if treasury_id is None:
                treasury_id = await connection.fetchval(
                    """
                    INSERT INTO treasury_accounts
                        (id,financial_account_id,network_id,asset_token_id,address,status)
                    VALUES ($1,$2,$3,$4,$5,'active')
                    RETURNING id
                    """,
                    uuid4(),
                    account_id,
                    network_id,
                    token_id,
                    "0x" + "a" * 40,
                )

            custody_id = await connection.fetchval(
                """
                INSERT INTO treasury_custody_records
                    (id,treasury_account_id,network_id,asset_token_id,
                     custody_mode,custody_provider,status)
                VALUES ($1,$2,$3,$4,'external_signer','mock-provider','pending')
                ON CONFLICT (treasury_account_id) DO UPDATE
                SET status='active'
                RETURNING id
                """,
                uuid4(),
                treasury_id,
                network_id,
                token_id,
            )
            provider = MockEvmSecp256k1Signer("0x" + "1" * 64)
            await connection.execute(
                "UPDATE treasury_accounts SET address=$1 WHERE id=$2",
                provider.address,
                treasury_id,
            )
            signer_id = f"mock-evm-{uuid4().hex}"
            existing_signer_id = await connection.fetchval(
                """
                SELECT external_signer_id
                FROM treasury_signer_identities
                WHERE custody_record_id=$1
                  AND public_key_fingerprint=$2
                LIMIT 1
                """,
                custody_id,
                provider.public_key_fingerprint,
            )
            if existing_signer_id is None:
                await connection.execute(
                    """
                    INSERT INTO treasury_signer_identities
                        (id,custody_record_id,treasury_account_id,external_signer_id,
                         public_key_fingerprint,status)
                    VALUES ($1,$2,$3,$4,$5,'active')
                    """,
                    uuid4(),
                    custody_id,
                    treasury_id,
                    signer_id,
                    provider.public_key_fingerprint,
                )
            else:
                signer_id = existing_signer_id
            await connection.execute(
                """
                INSERT INTO treasury_address_verifications
                    (id,treasury_account_id,network_id,asset_token_id,address,
                     public_key_fingerprint,verification_method,status,evidence_hash,verified_at)
                VALUES ($1,$2,$3,$4,$5,$6,'mock-test','verified','mock-proof',now())
                ON CONFLICT (treasury_account_id,address) DO UPDATE
                SET status='verified'
                """,
                uuid4(),
                treasury_id,
                network_id,
                token_id,
                provider.address,
                provider.public_key_fingerprint,
            )
            await connection.execute(
                "UPDATE treasury_custody_records SET status='active' WHERE id=$1",
                custody_id,
            )
            await connection.execute(
                """
                INSERT INTO treasury_approval_policies
                    (id,treasury_account_id,network_id,asset_token_id,
                     requires_two_approvers,per_transaction_limit,daily_limit,
                     network_limit,asset_limit,status)
                VALUES ($1,$2,$3,$4,FALSE,100,100,100,100,'active')
                ON CONFLICT (treasury_account_id) DO UPDATE
                SET status='active'
                """,
                uuid4(),
                treasury_id,
                network_id,
                token_id,
            )
            intent_id = uuid4()
            intent_fingerprint = "a" * 64
            replay_key = f"mock-pipeline-{uuid4().hex}"
            await connection.execute(
                """
                INSERT INTO treasury_settlement_intents
                    (id,treasury_account_id,network_id,asset_token_id,
                     destination_address,amount_base_units,estimated_network_fee,
                     idempotency_key,policy_version,intent_fingerprint,
                     owner_identity,status,expires_at)
                VALUES ($1,$2,$3,$4,$5,20000000,0.001,$6,
                        'stage2.6.2-treasury-intent-v1',$7,'owner-1',
                        'approved',now()+interval '1 hour')
                """,
                intent_id,
                treasury_id,
                network_id,
                token_id,
                "0x" + "b" * 40,
                replay_key,
                intent_fingerprint,
            )
            await connection.execute(
                """
                INSERT INTO treasury_settlement_approvals
                    (id,intent_id,treasury_account_id,network_id,asset_token_id,
                     actor_identity,intent_fingerprint,idempotency_key,status,
                     approved_at,approval_expires_at)
                VALUES ($1,$2,$3,$4,$5,'approver-1',$6,$7,'granted',
                        now(),now()+interval '30 minutes')
                """,
                uuid4(),
                intent_id,
                treasury_id,
                network_id,
                token_id,
                intent_fingerprint,
                f"approval-{uuid4().hex}",
            )
            unsigned = b"\x02" + rlp.encode(
                [
                    SEPOLIA_CHAIN_ID.to_bytes(8, "big").lstrip(b"\x00"),
                    b"\x07",
                    b"\x01",
                    b"\x0a",
                    (100_000).to_bytes(3, "big"),
                    bytes.fromhex("b" * 40),
                    b"",
                    b"",
                    [],
                ]
            )
            payload_hash = hashlib.sha256(unsigned).digest()
            signing_request = canonical_signing_fingerprint(
                (
                    CanonicalSigningField(1, TlvType.UUID, intent_id),
                    CanonicalSigningField(2, TlvType.STRING, "stage2.6.2-treasury-intent-v1"),
                    CanonicalSigningField(3, TlvType.STRING, "owner-1"),
                    CanonicalSigningField(
                        4,
                        TlvType.ADDRESS,
                        ("0x" + "b" * 40, "evm"),
                    ),
                    CanonicalSigningField(5, TlvType.UINT256, 20_000_000),
                    CanonicalSigningField(6, TlvType.UINT256, 1_000_000_000_000_000),
                    CanonicalSigningField(7, TlvType.STRING, "ethereum"),
                    CanonicalSigningField(8, TlvType.STRING, str(token_id)),
                    CanonicalSigningField(9, TlvType.BYTES, payload_hash),
                    CanonicalSigningField(10, TlvType.STRING, signer_id),
                    CanonicalSigningField(11, TlvType.BYTES, bytes.fromhex(intent_fingerprint)),
                    CanonicalSigningField(12, TlvType.STRING, replay_key),
                    CanonicalSigningField(
                        13,
                        TlvType.BYTES,
                        bytes.fromhex(provider.public_key_fingerprint),
                    ),
                )
            )
            await connection.execute(
                """
                INSERT INTO treasury_signing_authorizations
                    (id,intent_id,signer_id,signer_public_key_fingerprint,
                     signing_request_fingerprint,payload_hash,replay_key,status)
                VALUES ($1,$2,$3,$4,$5,$6,$7,'active')
                """,
                uuid4(),
                intent_id,
                signer_id,
                provider.public_key_fingerprint,
                signing_request.hex(),
                payload_hash.hex(),
                replay_key,
            )

        evm_transaction = EvmTreasuryTransaction(
            chain_id=SEPOLIA_CHAIN_ID,
            transaction_type=2,
            nonce=7,
            sender=provider.address,
            recipient="0x" + "b" * 40,
            value_wei=0,
            calldata=b"",
            gas_limit=100_000,
            max_fee_per_gas=10,
            max_priority_fee_per_gas=1,
            access_list=(),
            erc20_contract=None,
            erc20_amount_base_units=None,
            approved_fee_limit_wei=1_000_000,
            transaction_digest=payload_hash,
            unsigned_transaction=unsigned,
        )
        async with sessions() as session:
            async with session.begin():
                pipeline = MockTreasurySigningPipeline(
                    session,
                    evm_provider=provider,
                )
                record = await pipeline.run(
                    intent_id=intent_id,
                    signer_id=signer_id,
                    replay_key=replay_key,
                    signing_request_fingerprint=signing_request,
                    canonical_payload=unsigned,
                    evm_transaction=evm_transaction,
                )
        assert record.provider_type == "mock_evm"
        assert record.signature_format == "raw-rsv-65"
    finally:
        await connection.close()
        await engine.dispose()
