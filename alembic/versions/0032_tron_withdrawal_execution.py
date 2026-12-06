"""Persist signed TRON transactions and one-shot broadcast attempts.

Revision ID: 0032_tron_withdrawal_execution
Revises: 0031_tron_usdt_withdrawals
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0032_tron_withdrawal_execution"
down_revision = "0031_tron_usdt_withdrawals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            INSERT INTO supported_tokens
                (network_id, symbol, name, kind, decimals, coingecko_id, is_active)
            SELECT network.id, 'TRX', 'TRON', 'native', 6, 'tron', FALSE
            FROM supported_networks AS network
            WHERE network.key = 'tron_mainnet'
              AND NOT EXISTS (
                  SELECT 1 FROM supported_tokens AS token
                  WHERE token.network_id = network.id AND token.symbol = 'TRX'
              )
            """
        )
    )
    op.create_table(
        "tron_withdrawal_signed_transactions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("intent_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("signer_id", sa.String(length=128), nullable=False),
        sa.Column("signing_request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("unsigned_transaction_hash", sa.String(length=64), nullable=False),
        sa.Column("signed_transaction_hash", sa.String(length=64), nullable=False),
        sa.Column("transaction_id", sa.String(length=64), nullable=False),
        sa.Column("encrypted_signed_transaction", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["tron_withdrawal_intents.id"],
            name="fk_tron_withdrawal_signed_intent",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("intent_id", name="uq_tron_withdrawal_signed_intent"),
        sa.UniqueConstraint("transaction_id", name="uq_tron_withdrawal_signed_txid"),
        sa.CheckConstraint(
            "signing_request_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_signing_fingerprint",
        ),
        sa.CheckConstraint(
            "unsigned_transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_signed_unsigned_hash",
        ),
        sa.CheckConstraint(
            "signed_transaction_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_signed_transaction_hash",
        ),
        sa.CheckConstraint(
            "transaction_id ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_signed_transaction_id",
        ),
        sa.CheckConstraint("length(trim(signer_id)) > 0", name="ck_tron_withdrawal_signer"),
        sa.CheckConstraint(
            "length(encrypted_signed_transaction) > 0",
            name="ck_tron_withdrawal_signed_ciphertext",
        ),
    )
    op.create_table(
        "tron_withdrawal_broadcast_attempts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("intent_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("transaction_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("response_hash", sa.String(length=64), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["tron_withdrawal_intents.id"],
            name="fk_tron_withdrawal_broadcast_intent",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("intent_id", name="uq_tron_withdrawal_one_broadcast"),
        sa.UniqueConstraint("transaction_id", name="uq_tron_withdrawal_broadcast_txid"),
        sa.CheckConstraint(
            "status IN ('started', 'accepted', 'uncertain', 'rejected')",
            name="ck_tron_withdrawal_broadcast_status",
        ),
        sa.CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_broadcast_request_hash",
        ),
        sa.CheckConstraint(
            "response_hash IS NULL OR response_hash ~ '^[0-9a-f]{64}$'",
            name="ck_tron_withdrawal_broadcast_response_hash",
        ),
        sa.CheckConstraint(
            "(status = 'started' AND finished_at IS NULL) OR "
            "(status <> 'started' AND finished_at IS NOT NULL)",
            name="ck_tron_withdrawal_broadcast_completion",
        ),
    )
    op.create_index(
        "ix_tron_withdrawal_broadcast_status",
        "tron_withdrawal_broadcast_attempts",
        ["status", "started_at"],
    )
    op.execute(
        """
        CREATE FUNCTION guard_tron_withdrawal_execution_records() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_TABLE_NAME = 'tron_withdrawal_signed_transactions' THEN
                IF TG_OP = 'INSERT' THEN
                    IF NOT EXISTS (
                        SELECT 1 FROM tron_withdrawal_intents
                        WHERE id = NEW.intent_id
                          AND status = 'SIGNED'
                          AND unsigned_transaction_hash = NEW.unsigned_transaction_hash
                          AND signed_transaction_hash = NEW.signed_transaction_hash
                          AND transaction_id = NEW.transaction_id
                    ) THEN
                        RAISE EXCEPTION 'signed transaction does not match signed intent';
                    END IF;
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'signed TRON withdrawal records are immutable';
            END IF;
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'started'
                   OR NOT EXISTS (
                       SELECT 1 FROM tron_withdrawal_signed_transactions
                       WHERE intent_id = NEW.intent_id
                         AND transaction_id = NEW.transaction_id
                   ) THEN
                    RAISE EXCEPTION 'broadcast attempt does not match signed transaction';
                END IF;
                RETURN NEW;
            END IF;
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'TRON broadcast attempts cannot be deleted';
            END IF;
            IF (to_jsonb(NEW) - 'status' - 'response_hash' - 'error_code' - 'finished_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'status' - 'response_hash' - 'error_code' - 'finished_at') THEN
                RAISE EXCEPTION 'TRON broadcast attempt identity is immutable';
            END IF;
            IF OLD.status <> 'started'
               OR NEW.status NOT IN ('accepted', 'uncertain', 'rejected') THEN
                RAISE EXCEPTION 'invalid TRON broadcast attempt transition';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_tron_withdrawal_signed_immutable
        BEFORE INSERT OR UPDATE OR DELETE ON tron_withdrawal_signed_transactions
        FOR EACH ROW EXECUTE FUNCTION guard_tron_withdrawal_execution_records();
        CREATE TRIGGER trg_tron_withdrawal_broadcast_guard
        BEFORE INSERT OR UPDATE OR DELETE ON tron_withdrawal_broadcast_attempts
        FOR EACH ROW EXECUTE FUNCTION guard_tron_withdrawal_execution_records();

        CREATE FUNCTION guard_tron_withdrawal_resource_snapshot() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.resource_estimate::jsonb IS DISTINCT FROM OLD.resource_estimate::jsonb THEN
                RAISE EXCEPTION 'TRON withdrawal resource snapshot is immutable';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_tron_withdrawal_resource_snapshot
        BEFORE UPDATE ON tron_withdrawal_intents
        FOR EACH ROW EXECUTE FUNCTION guard_tron_withdrawal_resource_snapshot();
        """
    )


def downgrade() -> None:
    has_records = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM tron_withdrawal_signed_transactions) "
            "OR EXISTS (SELECT 1 FROM tron_withdrawal_broadcast_attempts)"
        )
    ).scalar()
    if has_records:
        raise RuntimeError(
            "Cannot downgrade TRON withdrawal execution while signed transactions "
            "or broadcast attempts exist"
        )
    op.execute(
        """
        DROP TRIGGER trg_tron_withdrawal_resource_snapshot ON tron_withdrawal_intents;
        DROP FUNCTION guard_tron_withdrawal_resource_snapshot();
        DROP TRIGGER trg_tron_withdrawal_broadcast_guard ON tron_withdrawal_broadcast_attempts;
        DROP TRIGGER trg_tron_withdrawal_signed_immutable ON tron_withdrawal_signed_transactions;
        DROP FUNCTION guard_tron_withdrawal_execution_records();
        """
    )
    op.drop_index(
        "ix_tron_withdrawal_broadcast_status",
        table_name="tron_withdrawal_broadcast_attempts",
    )
    op.drop_table("tron_withdrawal_broadcast_attempts")
    op.drop_table("tron_withdrawal_signed_transactions")
    op.execute(
        sa.text(
            """
            DELETE FROM supported_tokens
            WHERE symbol = 'TRX'
              AND network_id = (
                  SELECT id FROM supported_networks WHERE key = 'tron_mainnet'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM transfer_quotes
                  WHERE network_fee_token_id = supported_tokens.id
              )
            """
        )
    )
