"""Persist Ethereum withdrawal signing, broadcast, and recovery identity."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0064_ethereum_withdrawal_recovery"
down_revision = "0063_ethereum_mainnet"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "alembic_version",
        "version_num",
        existing_type=sa.String(length=32),
        type_=sa.String(length=64),
        existing_nullable=False,
    )
    op.create_table(
        "ethereum_withdrawal_executions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "operation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "financial_operations.id",
                name="fk_ethereum_withdrawal_execution_operation",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column(
            "quote_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "transfer_quotes.id",
                name="fk_ethereum_withdrawal_execution_quote",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column(
            "transaction_id",
            sa.Integer(),
            sa.ForeignKey(
                "transactions.id",
                name="fk_ethereum_withdrawal_execution_transaction",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column(
            "network_id",
            sa.Integer(),
            sa.ForeignKey(
                "supported_networks.id",
                name="fk_ethereum_withdrawal_execution_network",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("sender_address", sa.String(length=42), nullable=False),
        sa.Column("chain_id", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("nonce", sa.BigInteger(), nullable=True),
        sa.Column("signed_transaction_hash", sa.String(length=66), nullable=True),
        sa.Column("signer_id", sa.String(length=128), nullable=True),
        sa.Column(
            "broadcast_attempt_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column("broadcast_status", sa.String(length=16), nullable=True),
        sa.Column("broadcast_attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("broadcast_finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("broadcast_start_block", sa.BigInteger(), nullable=True),
        sa.Column("broadcast_response_hash", sa.String(length=66), nullable=True),
        sa.Column("replacement_tx_hash", sa.String(length=66), nullable=True),
        sa.Column(
            "recovery_status",
            sa.String(length=24),
            nullable=False,
            server_default="awaiting_signature",
        ),
        sa.Column("recovery_last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recovery_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "chain_id = 1",
            name="ck_ethereum_withdrawal_execution_chain",
        ),
        sa.CheckConstraint(
            "sender_address ~ '^0x[a-fA-F0-9]{40}$'",
            name="ck_ethereum_withdrawal_execution_sender",
        ),
        sa.CheckConstraint(
            "nonce IS NULL OR nonce >= 0",
            name="ck_ethereum_withdrawal_execution_nonce",
        ),
        sa.CheckConstraint(
            "(nonce IS NULL) = (signed_transaction_hash IS NULL)",
            name="ck_ethereum_withdrawal_execution_signed_identity",
        ),
        sa.CheckConstraint(
            "signed_transaction_hash IS NULL OR "
            "signed_transaction_hash ~ '^0x[a-fA-F0-9]{64}$'",
            name="ck_ethereum_withdrawal_execution_signed_hash",
        ),
        sa.CheckConstraint(
            "(signed_transaction_hash IS NULL AND signer_id IS NULL) OR "
            "(signed_transaction_hash IS NOT NULL AND "
            "length(trim(signer_id)) > 0)",
            name="ck_ethereum_withdrawal_execution_signer_identity",
        ),
        sa.CheckConstraint(
            "broadcast_attempt_count IN (0, 1)",
            name="ck_ethereum_withdrawal_execution_broadcast_once",
        ),
        sa.CheckConstraint(
            "(broadcast_attempt_count = 0 AND broadcast_status IS NULL "
            "AND broadcast_attempted_at IS NULL AND broadcast_finished_at IS NULL "
            "AND broadcast_response_hash IS NULL) OR "
            "(broadcast_attempt_count = 1 AND broadcast_status IN "
            "('started', 'accepted', 'rejected', 'uncertain') "
            "AND broadcast_attempted_at IS NOT NULL "
            "AND ((broadcast_status = 'started' AND broadcast_finished_at IS NULL) "
            "OR (broadcast_status <> 'started' AND broadcast_finished_at IS NOT NULL)))",
            name="ck_ethereum_withdrawal_execution_broadcast_state",
        ),
        sa.CheckConstraint(
            "broadcast_response_hash IS NULL OR "
            "broadcast_response_hash ~ '^0x[a-fA-F0-9]{64}$'",
            name="ck_ethereum_withdrawal_execution_response_hash",
        ),
        sa.CheckConstraint(
            "replacement_tx_hash IS NULL OR "
            "(signed_transaction_hash IS NOT NULL AND "
            "replacement_tx_hash ~ '^0x[a-fA-F0-9]{64}$' AND "
            "replacement_tx_hash <> signed_transaction_hash)",
            name="ck_ethereum_withdrawal_execution_replacement_hash",
        ),
        sa.CheckConstraint(
            "broadcast_start_block IS NULL OR broadcast_start_block >= 0",
            name="ck_ethereum_withdrawal_execution_start_block",
        ),
        sa.CheckConstraint(
            "recovery_status IN ('awaiting_signature', 'prepared', "
            "'signing', 'broadcast_uncertain', 'pending', 'confirmed', 'failed', "
            "'replaced', 'dropped', 'manual_review')",
            name="ck_ethereum_withdrawal_execution_recovery_status",
        ),
        sa.UniqueConstraint(
            "operation_id",
            name="uq_ethereum_withdrawal_execution_operation",
        ),
        sa.UniqueConstraint(
            "quote_id",
            name="uq_ethereum_withdrawal_execution_quote",
        ),
        sa.UniqueConstraint(
            "transaction_id",
            name="uq_ethereum_withdrawal_execution_transaction",
        ),
        sa.UniqueConstraint(
            "signed_transaction_hash",
            name="uq_ethereum_withdrawal_execution_signed_hash",
        ),
    )
    op.create_index(
        "uq_ethereum_withdrawal_execution_active_nonce",
        "ethereum_withdrawal_executions",
        ["network_id", "sender_address", "nonce"],
        unique=True,
        postgresql_where=sa.text(
            "nonce IS NOT NULL AND recovery_status IN "
            "('prepared', 'broadcast_uncertain', 'pending', 'replaced', "
            "'dropped', 'manual_review')"
        ),
    )
    op.create_index(
        "ix_ethereum_withdrawal_execution_recovery",
        "ethereum_withdrawal_executions",
        ["recovery_status", "broadcast_attempted_at"],
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION guard_ethereum_withdrawal_execution() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION 'Ethereum withdrawal execution history is immutable';
                END IF;
                IF NEW.operation_id IS DISTINCT FROM OLD.operation_id
                   OR NEW.quote_id IS DISTINCT FROM OLD.quote_id
                   OR NEW.transaction_id IS DISTINCT FROM OLD.transaction_id
                   OR NEW.network_id IS DISTINCT FROM OLD.network_id
                   OR NEW.sender_address IS DISTINCT FROM OLD.sender_address
                   OR NEW.chain_id IS DISTINCT FROM OLD.chain_id THEN
                    RAISE EXCEPTION 'Ethereum withdrawal execution identity is immutable';
                END IF;
                IF OLD.nonce IS NOT NULL
                   AND NEW.nonce IS DISTINCT FROM OLD.nonce THEN
                    RAISE EXCEPTION 'Ethereum withdrawal nonce is immutable';
                END IF;
                IF OLD.signed_transaction_hash IS NOT NULL
                   AND NEW.signed_transaction_hash
                       IS DISTINCT FROM OLD.signed_transaction_hash THEN
                    RAISE EXCEPTION 'Ethereum signed transaction hash is immutable';
                END IF;
                IF OLD.signer_id IS NOT NULL
                   AND NEW.signer_id IS DISTINCT FROM OLD.signer_id THEN
                    RAISE EXCEPTION 'Ethereum signer identity is immutable';
                END IF;
                IF OLD.broadcast_attempt_count = 1
                   AND NEW.broadcast_attempt_count <> 1 THEN
                    RAISE EXCEPTION 'Ethereum broadcast attempt cannot be reset';
                END IF;
                IF OLD.broadcast_attempt_count = 1
                   AND (NEW.broadcast_attempted_at
                            IS DISTINCT FROM OLD.broadcast_attempted_at
                        OR NEW.broadcast_start_block
                            IS DISTINCT FROM OLD.broadcast_start_block) THEN
                    RAISE EXCEPTION 'Ethereum broadcast attempt identity is immutable';
                END IF;
                IF NEW.broadcast_attempt_count = 1
                   AND OLD.broadcast_attempt_count = 0
                   AND NEW.broadcast_status <> 'started' THEN
                    RAISE EXCEPTION 'Ethereum broadcast attempt must be persisted as started';
                END IF;
                IF OLD.broadcast_response_hash IS NOT NULL
                   AND NEW.broadcast_response_hash
                       IS DISTINCT FROM OLD.broadcast_response_hash THEN
                    RAISE EXCEPTION 'Ethereum broadcast response hash is immutable';
                END IF;
                IF OLD.replacement_tx_hash IS NOT NULL
                   AND NEW.replacement_tx_hash
                       IS DISTINCT FROM OLD.replacement_tx_hash THEN
                    RAISE EXCEPTION 'Ethereum replacement transaction identity is immutable';
                END IF;
                RETURN NEW;
            END;
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TRIGGER ethereum_withdrawal_execution_guard
            BEFORE UPDATE OR DELETE ON ethereum_withdrawal_executions
            FOR EACH ROW EXECUTE FUNCTION guard_ethereum_withdrawal_execution()
            """
        )
    )


def downgrade() -> None:
    count = op.get_bind().execute(
        sa.text("SELECT count(*) FROM ethereum_withdrawal_executions")
    ).scalar_one()
    if count:
        raise RuntimeError(
            "Cannot remove Ethereum withdrawal execution history while records exist"
        )
    op.execute(
        sa.text(
            "DROP TRIGGER ethereum_withdrawal_execution_guard "
            "ON ethereum_withdrawal_executions"
        )
    )
    op.execute(sa.text("DROP FUNCTION guard_ethereum_withdrawal_execution()"))
    op.drop_index(
        "ix_ethereum_withdrawal_execution_recovery",
        table_name="ethereum_withdrawal_executions",
    )
    op.drop_index(
        "uq_ethereum_withdrawal_execution_active_nonce",
        table_name="ethereum_withdrawal_executions",
    )
    op.drop_table("ethereum_withdrawal_executions")
