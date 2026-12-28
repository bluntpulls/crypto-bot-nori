from __future__ import annotations

import hashlib
from uuid import UUID

import pytest
import rlp
from eth_account import Account
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.message import Message
from solders.pubkey import Pubkey
from spl.token.instructions import get_associated_token_address

from app.core import financial_execution
from app.core.treasury_crypto import (
    DEVNET_GENESIS_HASH,
    SEPOLIA_CHAIN_ID,
    SOLANA_MAINNET_GENESIS_HASH,
    CanonicalSigningField,
    EvmTreasuryTransaction,
    SolanaTreasuryTransaction,
    TlvType,
    canonical_signing_fingerprint,
    decode_tlv,
    encode_tlv,
    recover_evm_treasury_sender,
    validate_evm_transaction,
    validate_mainnet_evm_transaction,
    validate_mainnet_solana_transaction,
    validate_solana_transaction,
    verify_solana_ed25519_signature,
)
from app.services.treasury_signing_authorization import (
    TreasurySigningAuthorizationService,
)


def test_tlv_golden_vector_is_deterministic() -> None:
    intent_id = UUID("12345678-1234-5678-1234-567812345678")
    fields = (
        CanonicalSigningField(1, TlvType.UUID, intent_id),
        CanonicalSigningField(2, TlvType.STRING, "stage2.6.3.1"),
        CanonicalSigningField(5, TlvType.UINT256, 20_000_000),
        CanonicalSigningField(6, TlvType.UINT256, 500_000_000_000_000),
        CanonicalSigningField(
            4,
            TlvType.ADDRESS,
            ("0x" + "a" * 40, "evm"),
        ),
    )
    with pytest.raises(ValueError):
        encode_tlv(fields)
    ordered = (
        CanonicalSigningField(1, TlvType.UUID, intent_id),
        CanonicalSigningField(2, TlvType.STRING, "stage2.6.3.1"),
        CanonicalSigningField(
            4,
            TlvType.ADDRESS,
            ("0x" + "a" * 40, "evm"),
        ),
        CanonicalSigningField(5, TlvType.UINT256, 20_000_000),
        CanonicalSigningField(6, TlvType.UINT256, 500_000_000_000_000),
    )
    encoded = encode_tlv(ordered)
    assert encode_tlv(ordered) == encoded
    assert len(canonical_signing_fingerprint(ordered)) == 32
    decoded = decode_tlv(
        encoded,
        required_field_ids=frozenset({1, 2, 4, 5, 6}),
    )
    assert set(decoded) == {1, 2, 4, 5, 6}


def test_tlv_rejects_floating_point_and_overflow() -> None:
    with pytest.raises(ValueError):
        encode_tlv((CanonicalSigningField(5, TlvType.UINT256, 1.9),))
    with pytest.raises(ValueError):
        encode_tlv((CanonicalSigningField(5, TlvType.UINT256, 1 << 256),))


def test_tlv_rejects_duplicates_unknown_truncation_and_bad_types() -> None:
    with pytest.raises(ValueError):
        encode_tlv(
            (
                CanonicalSigningField(2, TlvType.STRING, "a"),
                CanonicalSigningField(1, TlvType.STRING, "b"),
            )
        )
    with pytest.raises(ValueError):
        encode_tlv(
            (
                CanonicalSigningField(1, TlvType.STRING, "b"),
                CanonicalSigningField(1, TlvType.STRING, "b"),
            )
        )
    valid = encode_tlv(
        (CanonicalSigningField(2, TlvType.STRING, "stage2.6.3.1"),)
    )
    with pytest.raises(ValueError):
        decode_tlv(valid[:-1])
    with pytest.raises(ValueError):
        decode_tlv(
            encode_tlv(
                (CanonicalSigningField(65535, TlvType.STRING, "unknown"),)
            )
        )


def test_evm_contract_validates_sepolia_and_recovers_fixed_test_key() -> None:
    private_key = "0x" + "1" * 64
    account = Account.from_key(private_key)
    unsigned = b"\x02" + rlp.encode(
        [
            SEPOLIA_CHAIN_ID.to_bytes(8, "big").lstrip(b"\x00"),
            (7).to_bytes(1, "big"),
            (1).to_bytes(1, "big"),
            (10).to_bytes(1, "big"),
            (100_000).to_bytes(3, "big"),
            bytes.fromhex("b" * 40),
            b"",
            bytes.fromhex("a9059cbb")
            + (int("a" * 40, 16)).to_bytes(32, "big")
            + (20_000_000).to_bytes(32, "big"),
            [],
        ]
    )
    digest = hashlib.sha256(unsigned).digest()
    signed = account.unsafe_sign_hash(digest)
    signature = signed.signature

    tx = EvmTreasuryTransaction(
        chain_id=SEPOLIA_CHAIN_ID,
        transaction_type=2,
        nonce=7,
        sender=account.address,
        recipient="0x" + "a" * 40,
        value_wei=0,
        calldata=bytes.fromhex("a9059cbb")
        + (int("a" * 40, 16)).to_bytes(32, "big")
        + (20_000_000).to_bytes(32, "big"),
        gas_limit=100_000,
        max_fee_per_gas=10,
        max_priority_fee_per_gas=1,
        access_list=(),
        erc20_contract="0x" + "b" * 40,
        erc20_amount_base_units=20_000_000,
        approved_fee_limit_wei=1_000_000,
        transaction_digest=digest,
        unsigned_transaction=unsigned,
    )
    validate_evm_transaction(tx)
    recovered = recover_evm_treasury_sender(digest, bytes(signature))
    assert recovered.lower() == account.address.lower()

    with pytest.raises(ValueError):
        validate_evm_transaction(
            EvmTreasuryTransaction(
                **{
                    **tx.__dict__,
                    "chain_id": 1,
                }
            )
        )

    mainnet_unsigned = b"\x02" + rlp.encode(
        [
            (1).to_bytes(1, "big"),
            (7).to_bytes(1, "big"),
            (1).to_bytes(1, "big"),
            (10).to_bytes(1, "big"),
            (100_000).to_bytes(3, "big"),
            bytes.fromhex("b" * 40),
            b"",
            bytes.fromhex("a9059cbb")
            + (int("a" * 40, 16)).to_bytes(32, "big")
            + (20_000_000).to_bytes(32, "big"),
            [],
        ]
    )
    ethereum_transaction = EvmTreasuryTransaction(
        **{
            **tx.__dict__,
            "chain_id": 1,
            "unsigned_transaction": mainnet_unsigned,
            "transaction_digest": hashlib.sha256(mainnet_unsigned).digest(),
        }
    )
    validate_mainnet_evm_transaction(ethereum_transaction, "ethereum")
    with pytest.raises(ValueError):
        validate_mainnet_evm_transaction(ethereum_transaction, "bsc")


def test_solana_contract_validates_devnet_and_rejects_invalid_signatures() -> None:
    source = Pubkey.from_string("11111111111111111111111111111111")
    destination = Pubkey.from_string("4vJ9JU1bJJE96FWSJKvHsmmFADCg4gpZQff4qxDCVd5R")
    mint = Pubkey.from_string("Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB")
    token_program = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
    compute_program = Pubkey.from_string(
        "ComputeBudget111111111111111111111111111111"
    )
    authority = source
    source_owner = source
    destination_owner = destination
    source_ata = get_associated_token_address(source_owner, mint)
    destination_ata = get_associated_token_address(destination_owner, mint)
    recent = Hash.default()
    instructions = (
        Instruction(
            compute_program,
            bytes([2]) + (200_000).to_bytes(4, "little"),
            [],
        ),
        Instruction(
            compute_program,
            bytes([3]) + (0).to_bytes(8, "little"),
            [],
        ),
        Instruction(
            token_program,
            bytes([12]) + (20_000_000).to_bytes(8, "little") + bytes([6]),
            (
                AccountMeta(source_ata, False, True),
                AccountMeta(mint, False, False),
                AccountMeta(destination_ata, False, True),
                AccountMeta(authority, True, False),
            ),
        ),
    )
    serialized_message = bytes(
        Message.new_with_blockhash(instructions, authority, recent)
    )
    message = Message.from_bytes(serialized_message)
    account_metas = tuple(str(key) for key in message.account_keys)
    transaction = SolanaTreasuryTransaction(
        genesis_hash=DEVNET_GENESIS_HASH,
        serialized_message=serialized_message,
        recent_blockhash=str(recent),
        source_ata=str(source_ata),
        destination_ata=str(destination_ata),
        token_mint=str(mint),
        fee_payer=str(authority),
        program_ids=(str(compute_program), str(token_program)),
        account_metas=account_metas,
        compute_unit_limit=200_000,
        approved_fee_lamports=10_000,
        amount_base_units=20_000_000,
        source_owner=str(source_owner),
        destination_owner=str(destination_owner),
        compute_unit_price_micro_lamports=0,
    )
    validate_solana_transaction(transaction)
    validate_mainnet_solana_transaction(
        SolanaTreasuryTransaction(
            **{
                **transaction.__dict__,
                "genesis_hash": SOLANA_MAINNET_GENESIS_HASH,
            }
        )
    )
    with pytest.raises(ValueError):
        validate_mainnet_solana_transaction(transaction)
    assert not verify_solana_ed25519_signature(
        b"\x00" * 32,
        transaction.serialized_message,
        b"\x00" * 64,
    )
    with pytest.raises(ValueError):
        validate_solana_transaction(
            SolanaTreasuryTransaction(
                **{
                    **transaction.__dict__,
                    "genesis_hash": "mainnet-genesis",
                }
            )
        )


@pytest.mark.asyncio
async def test_signing_authorization_reaches_unconditional_kill_switch() -> None:
    service = TreasurySigningAuthorizationService(session=None)  # type: ignore[arg-type]
    with pytest.raises(financial_execution.FinancialExecutionDisabledError):
        await service.validate(
            intent_id=UUID("12345678-1234-5678-1234-567812345678"),
            signing_request_fingerprint=b"\x00" * 32,
            signer_id="test-signer",
            signer_public_key_fingerprint=b"\x01" * 32,
            payload_hash=b"\x02" * 32,
            replay_key="test-replay",
            canonical_payload=b"offline-canonical-payload",
        )
