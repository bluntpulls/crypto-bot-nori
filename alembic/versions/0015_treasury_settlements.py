"""Add separate treasury accounts and non-executing settlement records.

Revision ID: 0015_treasury_settlements
Revises: 0014_financial_journal
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0015_treasury_settlements"
down_revision = "0014_financial_journal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "treasury_accounts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("financial_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("asset_token_id", sa.Integer(), nullable=False),
        sa.Column("address", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="unconfigured", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["financial_account_id", "network_id", "asset_token_id"],
            [
                "financial_accounts.id",
                "financial_accounts.network_id",
                "financial_accounts.asset_token_id",
            ],
            name="fk_treasury_account_financial_asset",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["network_id"],
            ["supported_networks.id"],
            name="fk_treasury_accounts_network_id_supported_networks",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["asset_token_id", "network_id"],
            ["supported_tokens.id", "supported_tokens.network_id"],
            name="fk_treasury_account_asset_network",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("financial_account_id", name="uq_treasury_financial_account"),
        sa.UniqueConstraint("network_id", "asset_token_id", name="uq_treasury_network_asset"),
        sa.CheckConstraint(
            "status IN ('unconfigured', 'active', 'disabled')",
            name="ck_treasury_account_status",
        ),
        sa.CheckConstraint(
            "address IS NULL OR length(trim(address)) > 0",
            name="ck_treasury_account_address",
        ),
        sa.CheckConstraint(
            "status <> 'active' OR address IS NOT NULL",
            name="ck_treasury_account_active_address",
        ),
    )
    op.create_table(
        "treasury_settlements",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("treasury_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("expected_amount", sa.Numeric(36, 18), nullable=False),
        sa.Column("expected_usd_amount", sa.Numeric(36, 18), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="queued", nullable=False),
        sa.Column("external_tx_hash", sa.String(length=128), nullable=True),
        sa.Column("reconciled_amount", sa.Numeric(36, 18), nullable=True),
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["treasury_account_id"],
            ["treasury_accounts.id"],
            name="fk_treasury_settlements_account_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_treasury_settlement_idempotency"),
        sa.CheckConstraint(
            "status IN ('queued', 'reconciled', 'exception', 'cancelled')",
            name="ck_treasury_settlement_status",
        ),
        sa.CheckConstraint(
            "expected_amount > 0 AND expected_usd_amount >= 0",
            name="ck_treasury_settlement_expected_amount",
        ),
        sa.CheckConstraint(
            "(status = 'reconciled' AND external_tx_hash IS NOT NULL "
            "AND reconciled_amount IS NOT NULL AND reconciled_at IS NOT NULL) OR "
            "(status <> 'reconciled' AND reconciled_at IS NULL)",
            name="ck_treasury_settlement_reconciliation",
        ),
    )
    op.create_table(
        "treasury_settlement_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("settlement_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("fee_assessment_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("amount", sa.Numeric(36, 18), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["settlement_id"],
            ["treasury_settlements.id"],
            name="fk_treasury_settlement_items_settlement_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["fee_assessment_id"],
            ["fee_assessments.id"],
            name="fk_treasury_settlement_items_fee_assessment_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("fee_assessment_id", name="uq_treasury_settlement_fee"),
        sa.CheckConstraint("amount > 0", name="ck_treasury_settlement_item_amount"),
    )
    op.create_index(
        "ix_treasury_settlements_status_created",
        "treasury_settlements",
        ["status", "created_at"],
    )
    op.create_foreign_key(
        "fk_financial_journals_settlement_id",
        "financial_journals",
        "treasury_settlements",
        ["settlement_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_financial_journal_settlement",
        "financial_journals",
        ["settlement_id"],
    )
    op.execute(
        """
        CREATE FUNCTION validate_treasury_account_link() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            account_type text;
        BEGIN
            SELECT accounts.account_type INTO account_type
            FROM financial_accounts AS accounts
            WHERE accounts.id = NEW.financial_account_id
              AND accounts.network_id = NEW.network_id
              AND accounts.asset_token_id = NEW.asset_token_id;
            IF account_type IS DISTINCT FROM 'treasury' THEN
                RAISE EXCEPTION
                    'treasury metadata must reference a matching treasury financial account';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_account_link
        BEFORE INSERT OR UPDATE ON treasury_accounts
        FOR EACH ROW EXECUTE FUNCTION validate_treasury_account_link();

        CREATE FUNCTION guard_treasury_account() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'treasury accounts cannot be deleted';
            END IF;
            IF (to_jsonb(NEW) - 'address' - 'status')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'address' - 'status') THEN
                RAISE EXCEPTION 'treasury account identity is immutable';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_account_guard
        BEFORE UPDATE OR DELETE ON treasury_accounts
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_account();

        CREATE FUNCTION require_treasury_account_metadata() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.account_type = 'treasury'
               AND NOT EXISTS (
                   SELECT 1 FROM treasury_accounts
                   WHERE financial_account_id = NEW.id
               ) THEN
                RAISE EXCEPTION 'treasury financial account requires treasury metadata';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE CONSTRAINT TRIGGER trg_financial_account_requires_treasury_metadata
        AFTER INSERT OR UPDATE ON financial_accounts
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION require_treasury_account_metadata();

        CREATE FUNCTION validate_treasury_settlement_item() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            settlement_token_id integer;
            settlement_network_id integer;
            assessment_token_id integer;
            assessment_network_id integer;
            assessment_amount numeric;
            assessment_status text;
        BEGIN
            SELECT treasury.asset_token_id, treasury.network_id
            INTO settlement_token_id, settlement_network_id
            FROM treasury_settlements AS settlement
            JOIN treasury_accounts AS treasury
              ON treasury.id = settlement.treasury_account_id
            WHERE settlement.id = NEW.settlement_id;

            SELECT fees.fee_token_id, fees.network_id, fees.fee_amount, fees.status
            INTO assessment_token_id, assessment_network_id, assessment_amount, assessment_status
            FROM fee_assessments AS fees
            WHERE fees.id = NEW.fee_assessment_id;

            IF settlement_token_id IS NULL
               OR assessment_token_id IS NULL
               OR assessment_status NOT IN ('accrued', 'reconciled')
               OR settlement_token_id <> assessment_token_id
               OR settlement_network_id <> assessment_network_id
               OR NEW.amount <> assessment_amount THEN
                RAISE EXCEPTION 'settlement item does not match an accrued fee assessment';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_settlement_item_validate
        BEFORE INSERT OR UPDATE ON treasury_settlement_items
        FOR EACH ROW EXECUTE FUNCTION validate_treasury_settlement_item();

        CREATE FUNCTION guard_treasury_settlement_item() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'treasury settlement items are append-only';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_settlement_item_immutable
        BEFORE UPDATE OR DELETE ON treasury_settlement_items
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_settlement_item();

        CREATE FUNCTION guard_treasury_settlement() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'treasury settlement records cannot be deleted';
            END IF;
            IF (to_jsonb(NEW) - 'status' - 'external_tx_hash'
                - 'reconciled_amount' - 'reconciled_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'status' - 'external_tx_hash'
                - 'reconciled_amount' - 'reconciled_at') THEN
                RAISE EXCEPTION 'treasury settlement identity is immutable';
            END IF;
            IF OLD.status <> NEW.status AND NOT (
                (OLD.status = 'queued' AND NEW.status IN ('reconciled', 'exception', 'cancelled'))
                OR (
                    OLD.status = 'exception'
                    AND NEW.status IN ('queued', 'reconciled', 'cancelled')
                )
            ) THEN
                RAISE EXCEPTION 'invalid treasury settlement status transition';
            END IF;
            IF NEW.status = OLD.status
               AND (NEW.external_tx_hash IS DISTINCT FROM OLD.external_tx_hash
                    OR NEW.reconciled_amount IS DISTINCT FROM OLD.reconciled_amount
                    OR NEW.reconciled_at IS DISTINCT FROM OLD.reconciled_at) THEN
                RAISE EXCEPTION 'reconciliation details require a status transition';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_treasury_settlement_guard
        BEFORE UPDATE OR DELETE ON treasury_settlements
        FOR EACH ROW EXECUTE FUNCTION guard_treasury_settlement();
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("treasury_settlement_items", "treasury_settlements", "treasury_accounts"):
        has_rows = bind.execute(
            sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})")
        ).scalar()
        if has_rows:
            raise RuntimeError(
                f"Cannot drop treasury schema while {table} records exist"
            )
    has_treasury_accounts = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM financial_accounts WHERE account_type = 'treasury')"
        )
    ).scalar()
    if has_treasury_accounts:
        raise RuntimeError(
            "Cannot drop treasury schema while treasury financial accounts exist"
        )
    has_settlement_journals = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM financial_journals WHERE settlement_id IS NOT NULL)"
        )
    ).scalar()
    if has_settlement_journals:
        raise RuntimeError(
            "Cannot drop treasury schema while settlement journal records exist"
        )

    op.execute("DROP TRIGGER trg_treasury_settlement_item_immutable ON treasury_settlement_items")
    op.execute("DROP FUNCTION guard_treasury_settlement_item()")
    op.execute("DROP TRIGGER trg_treasury_settlement_item_validate ON treasury_settlement_items")
    op.execute("DROP FUNCTION validate_treasury_settlement_item()")
    op.execute("DROP TRIGGER trg_treasury_settlement_guard ON treasury_settlements")
    op.execute("DROP FUNCTION guard_treasury_settlement()")
    op.execute(
        "DROP TRIGGER trg_financial_account_requires_treasury_metadata ON financial_accounts"
    )
    op.execute("DROP FUNCTION require_treasury_account_metadata()")
    op.execute("DROP TRIGGER trg_treasury_account_guard ON treasury_accounts")
    op.execute("DROP FUNCTION guard_treasury_account()")
    op.execute("DROP TRIGGER trg_treasury_account_link ON treasury_accounts")
    op.execute("DROP FUNCTION validate_treasury_account_link()")
    op.drop_constraint(
        "uq_financial_journal_settlement",
        "financial_journals",
        type_="unique",
    )
    op.drop_constraint(
        "fk_financial_journals_settlement_id",
        "financial_journals",
        type_="foreignkey",
    )
    op.drop_index("ix_treasury_settlements_status_created", table_name="treasury_settlements")
    op.drop_table("treasury_settlement_items")
    op.drop_table("treasury_settlements")
    op.drop_table("treasury_accounts")
