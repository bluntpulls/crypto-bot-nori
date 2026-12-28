"""Persist Solana withdrawal intents, reservations and review audit history."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0071_solana_withdrawal_reservations"
down_revision = "0070_solana_token_account_observation"
branch_labels = None
depends_on = None

_STATES = (
    "'requested', 'quoted', 'reserved', 'pending_review', 'approved', "
    "'rejected', 'expired', 'signing_pending', 'signed', 'broadcast_pending', "
    "'broadcast_unknown', 'submitted', 'confirmed', 'finalized', 'failed', "
    "'recovery_required'"
)


def upgrade() -> None:
    op.create_table(
        "solana_withdrawal_intents",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("quote_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("operation_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("wallet_id", sa.Integer(), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("network_key", sa.String(length=32), nullable=False),
        sa.Column("chain_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("asset_symbol", sa.String(length=32), nullable=False),
        sa.Column("asset_kind", sa.String(length=16), nullable=False),
        sa.Column("mint_address", sa.String(length=64), nullable=True),
        sa.Column("token_program_id", sa.String(length=64), nullable=True),
        sa.Column("destination_address", sa.String(length=64), nullable=False),
        sa.Column("destination_token_account", sa.String(length=64), nullable=True),
        sa.Column("amount_base_units", sa.Numeric(precision=20, scale=0), nullable=False),
        sa.Column("base_fee_lamports", sa.BigInteger(), nullable=False),
        sa.Column("priority_fee_lamports", sa.BigInteger(), nullable=False),
        sa.Column("compute_unit_limit", sa.Integer(), nullable=False),
        sa.Column("compute_unit_price_micro_lamports", sa.BigInteger(), nullable=False),
        sa.Column(
            "rent_reserve_lamports",
            sa.BigInteger(),
            server_default="0",
            nullable=False,
        ),
        sa.Column("required_sol_reserve_lamports", sa.BigInteger(), nullable=False),
        sa.Column("quote_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default=sa.text("'quoted'"),
            nullable=False,
        ),
        sa.Column("transaction_signature", sa.String(length=88), nullable=True),
        sa.Column("blockhash", sa.String(length=64), nullable=True),
        sa.Column("last_valid_block_height", sa.BigInteger(), nullable=True),
        sa.Column("confirmation_slot", sa.BigInteger(), nullable=True),
        sa.Column("finalized_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "recovery_status",
            sa.String(length=32),
            server_default=sa.text("'not_required'"),
            nullable=False,
        ),
        sa.Column("recovery_last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recovery_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"status IN ({_STATES})",
            name="ck_solana_withdrawal_intent_status",
        ),
        sa.CheckConstraint(
            "network_key = 'solana_mainnet' AND chain_id = 101 "
            "AND asset_kind IN ('native', 'spl')",
            name="ck_solana_withdrawal_intent_network_asset",
        ),
        sa.CheckConstraint(
            "(asset_kind = 'native' AND mint_address IS NULL "
            "AND token_program_id IS NULL AND destination_token_account IS NULL) OR "
            "(asset_kind = 'spl' AND mint_address IS NOT NULL "
            "AND token_program_id IS NOT NULL "
            "AND destination_token_account IS NOT NULL)",
            name="ck_solana_withdrawal_intent_token_identity",
        ),
        sa.CheckConstraint(
            "amount_base_units > 0 AND base_fee_lamports >= 0 "
            "AND priority_fee_lamports >= 0 AND compute_unit_limit > 0 "
            "AND compute_unit_price_micro_lamports >= 0 "
            "AND rent_reserve_lamports >= 0 "
            "AND required_sol_reserve_lamports >= 0",
            name="ck_solana_withdrawal_intent_amounts",
        ),
        sa.CheckConstraint(
            "required_sol_reserve_lamports = base_fee_lamports "
            "+ priority_fee_lamports + rent_reserve_lamports",
            name="ck_solana_withdrawal_intent_sol_reserve",
        ),
        sa.CheckConstraint(
            "recovery_status IN ('not_required', 'pending', 'recovery_required')",
            name="ck_solana_withdrawal_intent_recovery_status",
        ),
        sa.CheckConstraint(
            "blockhash IS NULL OR length(trim(blockhash)) BETWEEN 1 AND 64",
            name="ck_solana_withdrawal_intent_blockhash",
        ),
        sa.ForeignKeyConstraint(
            ["quote_id"],
            ["transfer_quotes.id"],
            name="fk_solana_withdrawal_intent_quote",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["operation_id"],
            ["financial_operations.id"],
            name="fk_solana_withdrawal_intent_operation",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_solana_withdrawal_intent_network",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_solana_withdrawal_intent_asset_network",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["wallet_id", "user_id"],
            ["wallets.id", "wallets.user_id"],
            name="fk_solana_withdrawal_intent_wallet_owner",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("quote_id", name="uq_solana_withdrawal_intent_quote"),
        sa.UniqueConstraint("operation_id", name="uq_solana_withdrawal_intent_operation"),
        sa.UniqueConstraint(
            "transaction_signature",
            name="uq_solana_withdrawal_intent_signature",
        ),
    )
    op.create_index(
        "ix_solana_withdrawal_intent_status_updated",
        "solana_withdrawal_intents",
        ["status", "updated_at"],
    )
    op.create_table(
        "solana_withdrawal_audit_events",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("intent_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("from_state", sa.String(length=24), nullable=True),
        sa.Column("to_state", sa.String(length=24), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("event_key", sa.String(length=128), nullable=False),
        sa.Column("evidence_hash", sa.String(length=64), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"from_state IS NULL OR from_state IN ({_STATES})",
            name="ck_solana_withdrawal_audit_from_state",
        ),
        sa.CheckConstraint(
            f"to_state IN ({_STATES})",
            name="ck_solana_withdrawal_audit_to_state",
        ),
        sa.CheckConstraint(
            "length(trim(actor)) > 0 AND length(trim(event_key)) > 0",
            name="ck_solana_withdrawal_audit_identity",
        ),
        sa.CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_solana_withdrawal_audit_evidence_hash",
        ),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["solana_withdrawal_intents.id"],
            name="fk_solana_withdrawal_audit_intent",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "intent_id",
            "event_key",
            name="uq_solana_withdrawal_audit_event_key",
        ),
    )
    op.create_index(
        "ix_solana_withdrawal_audit_intent_created",
        "solana_withdrawal_audit_events",
        ["intent_id", "created_at"],
    )
    op.execute(
        """
        CREATE FUNCTION guard_solana_withdrawal_intent() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Solana withdrawal intent history is immutable';
            END IF;
            IF ROW(
                NEW.quote_id, NEW.user_id, NEW.wallet_id, NEW.network_id,
                NEW.network_key, NEW.chain_id, NEW.asset_token_id,
                NEW.asset_symbol, NEW.asset_kind, NEW.mint_address,
                NEW.token_program_id, NEW.destination_address,
                NEW.destination_token_account, NEW.amount_base_units,
                NEW.base_fee_lamports, NEW.priority_fee_lamports,
                NEW.compute_unit_limit, NEW.compute_unit_price_micro_lamports,
                NEW.rent_reserve_lamports, NEW.required_sol_reserve_lamports,
                NEW.quote_expires_at
            ) IS DISTINCT FROM ROW(
                OLD.quote_id, OLD.user_id, OLD.wallet_id, OLD.network_id,
                OLD.network_key, OLD.chain_id, OLD.asset_token_id,
                OLD.asset_symbol, OLD.asset_kind, OLD.mint_address,
                OLD.token_program_id, OLD.destination_address,
                OLD.destination_token_account, OLD.amount_base_units,
                OLD.base_fee_lamports, OLD.priority_fee_lamports,
                OLD.compute_unit_limit, OLD.compute_unit_price_micro_lamports,
                OLD.rent_reserve_lamports, OLD.required_sol_reserve_lamports,
                OLD.quote_expires_at
            ) THEN
                RAISE EXCEPTION 'Solana withdrawal request identity is immutable';
            END IF;
            IF NEW.operation_id IS DISTINCT FROM OLD.operation_id
               AND (OLD.operation_id IS NOT NULL OR NEW.operation_id IS NULL) THEN
                RAISE EXCEPTION 'Solana withdrawal operation identity is immutable';
            END IF;
            IF (OLD.transaction_signature IS NOT NULL
                AND NEW.transaction_signature IS DISTINCT FROM OLD.transaction_signature)
               OR (OLD.blockhash IS NOT NULL
                AND NEW.blockhash IS DISTINCT FROM OLD.blockhash)
               OR (OLD.last_valid_block_height IS NOT NULL
                AND NEW.last_valid_block_height IS DISTINCT FROM OLD.last_valid_block_height)
               OR (OLD.confirmation_slot IS NOT NULL
                AND NEW.confirmation_slot IS DISTINCT FROM OLD.confirmation_slot)
               OR (OLD.finalized_at IS NOT NULL
                AND NEW.finalized_at IS DISTINCT FROM OLD.finalized_at) THEN
                RAISE EXCEPTION 'Persisted Solana transaction evidence is immutable';
            END IF;
            IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
                (OLD.status = 'requested' AND NEW.status = 'quoted')
                OR (OLD.status = 'quoted' AND NEW.status IN
                    ('reserved', 'expired', 'recovery_required'))
                OR (OLD.status = 'reserved' AND NEW.status = 'pending_review')
                OR (OLD.status = 'pending_review' AND NEW.status IN
                    ('approved', 'rejected', 'expired', 'recovery_required'))
                OR (OLD.status = 'approved' AND NEW.status IN
                    ('signing_pending', 'recovery_required'))
                OR (OLD.status = 'signing_pending' AND NEW.status IN
                    ('signed', 'recovery_required'))
                OR (OLD.status = 'signed' AND NEW.status IN
                    ('broadcast_pending', 'recovery_required'))
                OR (OLD.status = 'broadcast_pending' AND NEW.status IN
                    ('broadcast_unknown', 'submitted', 'recovery_required'))
                OR (OLD.status = 'broadcast_unknown' AND NEW.status IN
                    ('submitted', 'confirmed', 'failed', 'recovery_required'))
                OR (OLD.status = 'submitted' AND NEW.status IN
                    ('confirmed', 'finalized', 'failed', 'recovery_required'))
                OR (OLD.status = 'confirmed' AND NEW.status IN
                    ('finalized', 'recovery_required'))
                OR (OLD.status = 'recovery_required' AND NEW.status IN
                    ('broadcast_unknown', 'submitted', 'confirmed', 'finalized', 'failed'))
            ) THEN
                RAISE EXCEPTION 'Invalid Solana withdrawal state transition';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_solana_withdrawal_intent_guard
        BEFORE UPDATE OR DELETE ON solana_withdrawal_intents
        FOR EACH ROW EXECUTE FUNCTION guard_solana_withdrawal_intent();
        """
    )
    op.execute(
        """
        CREATE FUNCTION require_solana_withdrawal_audit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'quoted'
                   OR NOT EXISTS (
                       SELECT 1 FROM solana_withdrawal_audit_events
                       WHERE intent_id = NEW.id
                         AND from_state IS NULL
                         AND to_state = 'requested'
                   )
                   OR NOT EXISTS (
                       SELECT 1 FROM solana_withdrawal_audit_events
                       WHERE intent_id = NEW.id
                         AND from_state = 'requested'
                         AND to_state = 'quoted'
                   ) THEN
                    RAISE EXCEPTION 'Solana withdrawal intent requires quote audit history';
                END IF;
            ELSIF NEW.status IS DISTINCT FROM OLD.status AND NOT EXISTS (
                SELECT 1 FROM solana_withdrawal_audit_events
                WHERE intent_id = NEW.id
                  AND from_state = OLD.status
                  AND to_state = NEW.status
            ) THEN
                RAISE EXCEPTION 'Solana withdrawal state change requires an audit event';
            END IF;
            RETURN NULL;
        END;
        $$;
        CREATE CONSTRAINT TRIGGER trg_solana_withdrawal_transition_audit
        AFTER INSERT OR UPDATE ON solana_withdrawal_intents
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION require_solana_withdrawal_audit();
        """
    )
    op.execute(
        """
        CREATE FUNCTION guard_solana_withdrawal_audit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Solana withdrawal audit history is append-only';
        END;
        $$;
        CREATE TRIGGER trg_solana_withdrawal_audit_append_only
        BEFORE UPDATE OR DELETE ON solana_withdrawal_audit_events
        FOR EACH ROW EXECUTE FUNCTION guard_solana_withdrawal_audit();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER trg_solana_withdrawal_audit_append_only "
        "ON solana_withdrawal_audit_events"
    )
    op.execute("DROP FUNCTION guard_solana_withdrawal_audit()")
    op.execute(
        "DROP TRIGGER trg_solana_withdrawal_transition_audit "
        "ON solana_withdrawal_intents"
    )
    op.execute("DROP FUNCTION require_solana_withdrawal_audit()")
    op.execute(
        "DROP TRIGGER trg_solana_withdrawal_intent_guard "
        "ON solana_withdrawal_intents"
    )
    op.execute("DROP FUNCTION guard_solana_withdrawal_intent()")
    op.drop_index(
        "ix_solana_withdrawal_audit_intent_created",
        table_name="solana_withdrawal_audit_events",
    )
    op.drop_table("solana_withdrawal_audit_events")
    op.drop_index(
        "ix_solana_withdrawal_intent_status_updated",
        table_name="solana_withdrawal_intents",
    )
    op.drop_table("solana_withdrawal_intents")
