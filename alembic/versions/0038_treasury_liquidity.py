"""Track verified Treasury liquidity and payout reservations.

Revision ID: 0038_treasury_liquidity
Revises: 0037_shared_tron_execution
"""

from __future__ import annotations

from alembic import op

revision = "0038_treasury_liquidity"
down_revision = "0037_shared_tron_execution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE treasury_liquidity_positions (
            id uuid PRIMARY KEY,
            treasury_account_id uuid NOT NULL UNIQUE,
            network_id integer NOT NULL,
            asset_token_id integer NOT NULL,
            verified_balance_base_units numeric(78, 0) NOT NULL
                CHECK (verified_balance_base_units >= 0),
            observed_block_number bigint NOT NULL CHECK (observed_block_number >= 0),
            observed_block_id varchar(64) NOT NULL
                CHECK (observed_block_id ~ '^[0-9a-f]{64}$'),
            evidence_hash varchar(64) NOT NULL
                CHECK (evidence_hash ~ '^[0-9a-f]{64}$'),
            requires_refresh boolean NOT NULL DEFAULT false,
            verified_at timestamptz NOT NULL,
            CONSTRAINT fk_treasury_liquidity_account_asset
                FOREIGN KEY (treasury_account_id, network_id, asset_token_id)
                REFERENCES treasury_accounts (id, network_id, asset_token_id)
                ON DELETE RESTRICT
        );

        CREATE TABLE treasury_liquidity_reservations (
            id uuid PRIMARY KEY,
            execution_id uuid NOT NULL UNIQUE
                REFERENCES treasury_tron_payout_executions (id) ON DELETE RESTRICT,
            treasury_account_id uuid NOT NULL,
            network_id integer NOT NULL,
            asset_token_id integer NOT NULL,
            amount_base_units numeric(78, 0) NOT NULL
                CHECK (amount_base_units > 0),
            status varchar(16) NOT NULL DEFAULT 'reserved'
                CHECK (status IN ('reserved', 'settled', 'released')),
            created_at timestamptz NOT NULL DEFAULT now(),
            settled_at timestamptz,
            released_at timestamptz,
            CONSTRAINT fk_treasury_liquidity_reservation_account_asset
                FOREIGN KEY (treasury_account_id, network_id, asset_token_id)
                REFERENCES treasury_accounts (id, network_id, asset_token_id)
                ON DELETE RESTRICT
        );
        CREATE INDEX ix_treasury_liquidity_reservations_account_status
            ON treasury_liquidity_reservations
                (treasury_account_id, status);

        CREATE TABLE treasury_liquidity_events (
            id uuid PRIMARY KEY,
            position_id uuid NOT NULL
                REFERENCES treasury_liquidity_positions (id) ON DELETE RESTRICT,
            execution_id uuid
                REFERENCES treasury_tron_payout_executions (id) ON DELETE RESTRICT,
            event_type varchar(24) NOT NULL
                CHECK (event_type IN (
                    'balance_verified', 'prefunded', 'balance_adjustment',
                    'reserved', 'released', 'settled', 'network_fee'
                )),
            amount_base_units numeric(78, 0)
                CHECK (amount_base_units IS NULL OR amount_base_units > 0),
            direction varchar(8)
                CHECK (direction IS NULL OR direction IN ('in', 'out')),
            observed_block_number bigint
                CHECK (observed_block_number IS NULL OR observed_block_number >= 0),
            observed_block_id varchar(64)
                CHECK (observed_block_id IS NULL OR
                       observed_block_id ~ '^[0-9a-f]{64}$'),
            evidence_hash varchar(64)
                CHECK (evidence_hash IS NULL OR evidence_hash ~ '^[0-9a-f]{64}$'),
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX ix_treasury_liquidity_events_position_created
            ON treasury_liquidity_events (position_id, created_at);
        CREATE UNIQUE INDEX uq_treasury_liquidity_balance_event_block
            ON treasury_liquidity_events
                (position_id, observed_block_number, event_type)
            WHERE observed_block_number IS NOT NULL
              AND event_type IN ('balance_verified', 'prefunded', 'balance_adjustment');

        ALTER TABLE financial_journals
            ALTER COLUMN journal_type TYPE varchar(32),
            ADD COLUMN treasury_liquidity_event_id uuid,
            ADD CONSTRAINT fk_financial_journal_treasury_liquidity_event
                FOREIGN KEY (treasury_liquidity_event_id)
                REFERENCES treasury_liquidity_events (id) ON DELETE RESTRICT,
            DROP CONSTRAINT ck_financial_journal_type,
            ADD CONSTRAINT ck_financial_journal_type
                CHECK (journal_type IN (
                    'reservation', 'accrual', 'release', 'reversal',
                    'settlement', 'deposit', 'deposit_reversal', 'internal_transfer',
                    'withdrawal_reservation', 'withdrawal_release',
                    'withdrawal_settlement', 'treasury_payout_source',
                    'treasury_payout_dest', 'treasury_payout_asset',
                    'treasury_network_fee', 'treasury_liquidity_funding'
                )),
            DROP CONSTRAINT ck_financial_journal_reference,
            ADD CONSTRAINT ck_financial_journal_reference
                CHECK (
                    (journal_type = 'settlement'
                     AND operation_id IS NULL
                     AND settlement_id IS NOT NULL
                     AND deposit_observation_id IS NULL
                     AND treasury_payout_execution_id IS NULL
                     AND treasury_liquidity_event_id IS NULL)
                    OR (journal_type IN ('deposit', 'deposit_reversal')
                        AND operation_id IS NULL
                        AND settlement_id IS NULL
                        AND deposit_observation_id IS NOT NULL
                        AND treasury_payout_execution_id IS NULL
                        AND treasury_liquidity_event_id IS NULL)
                    OR (journal_type IN (
                        'treasury_payout_source', 'treasury_payout_dest',
                        'treasury_payout_asset', 'treasury_network_fee'
                    )
                        AND operation_id IS NULL
                        AND settlement_id IS NULL
                        AND deposit_observation_id IS NULL
                        AND treasury_payout_execution_id IS NOT NULL
                        AND treasury_liquidity_event_id IS NULL)
                    OR (journal_type = 'treasury_liquidity_funding'
                        AND operation_id IS NULL
                        AND settlement_id IS NULL
                        AND deposit_observation_id IS NULL
                        AND treasury_payout_execution_id IS NULL
                        AND treasury_liquidity_event_id IS NOT NULL)
                    OR (journal_type NOT IN (
                        'settlement', 'deposit', 'deposit_reversal',
                        'treasury_payout_source', 'treasury_payout_dest',
                        'treasury_payout_asset', 'treasury_network_fee',
                        'treasury_liquidity_funding'
                    )
                        AND operation_id IS NOT NULL
                        AND settlement_id IS NULL
                        AND deposit_observation_id IS NULL
                        AND treasury_payout_execution_id IS NULL
                        AND treasury_liquidity_event_id IS NULL)
                ),
            DROP CONSTRAINT ck_financial_journal_treasury_payout_identity,
            ADD CONSTRAINT ck_financial_journal_treasury_payout_identity
                CHECK (
                    (journal_type IN (
                        'treasury_payout_source', 'treasury_payout_dest',
                        'treasury_payout_asset', 'treasury_network_fee'
                    )
                     AND treasury_payout_execution_id IS NOT NULL
                     AND treasury_payout_leg IS NOT NULL
                     AND treasury_payout_network_id IS NOT NULL
                     AND treasury_payout_asset_token_id IS NOT NULL
                     AND (
                         (journal_type = 'treasury_payout_source'
                          AND treasury_payout_leg = 'source'
                          AND treasury_payout_bridge_rate = 1)
                         OR (journal_type = 'treasury_payout_dest'
                             AND treasury_payout_leg = 'destination'
                             AND treasury_payout_bridge_rate = 1)
                         OR (journal_type = 'treasury_payout_asset'
                             AND treasury_payout_leg = 'asset'
                             AND treasury_payout_bridge_rate IS NULL)
                         OR (journal_type = 'treasury_network_fee'
                             AND treasury_payout_leg = 'network_fee'
                             AND treasury_payout_bridge_rate IS NULL)
                     ))
                    OR (journal_type NOT IN (
                        'treasury_payout_source', 'treasury_payout_dest',
                        'treasury_payout_asset', 'treasury_network_fee'
                    )
                     AND treasury_payout_execution_id IS NULL
                     AND treasury_payout_leg IS NULL
                     AND treasury_payout_network_id IS NULL
                     AND treasury_payout_asset_token_id IS NULL
                     AND treasury_payout_bridge_rate IS NULL)
                );

        ALTER TABLE financial_journals
            ADD CONSTRAINT ck_financial_journal_treasury_liquidity_event
                CHECK (
                    (journal_type = 'treasury_liquidity_funding'
                     AND treasury_liquidity_event_id IS NOT NULL)
                    OR (journal_type <> 'treasury_liquidity_funding'
                        AND treasury_liquidity_event_id IS NULL)
                );

        ALTER TABLE financial_accounts
            DROP CONSTRAINT ck_financial_account_type,
            ADD CONSTRAINT ck_financial_account_type
                CHECK (account_type IN (
                    'customer_wallet', 'customer_reserved', 'platform_fee_payable',
                    'platform_revenue', 'treasury', 'deposit_clearing',
                    'withdrawal_clearing', 'treasury_bridge_clearing',
                    'treasury_payout_clearing', 'treasury_actual_asset',
                    'treasury_funding_clearing', 'treasury_network_expense'
                ));

        CREATE OR REPLACE FUNCTION prevent_treasury_liquidity_event_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Treasury liquidity event history is immutable';
        END;
        $$;
        CREATE TRIGGER trg_treasury_liquidity_event_append_only
            BEFORE UPDATE OR DELETE ON treasury_liquidity_events
            FOR EACH ROW EXECUTE FUNCTION prevent_treasury_liquidity_event_mutation();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM treasury_liquidity_positions)
               OR EXISTS (SELECT 1 FROM treasury_liquidity_reservations)
               OR EXISTS (SELECT 1 FROM treasury_liquidity_events)
               OR EXISTS (
                   SELECT 1 FROM financial_journals
                   WHERE treasury_liquidity_event_id IS NOT NULL
                      OR journal_type IN (
                          'treasury_payout_asset', 'treasury_network_fee'
                      )
               )
               OR EXISTS (
                   SELECT 1 FROM financial_accounts
                   WHERE account_type IN (
                       'treasury_actual_asset', 'treasury_funding_clearing',
                       'treasury_network_expense'
                   )
               ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while Treasury liquidity records exist';
            END IF;
        END;
        $$;

        DROP TRIGGER trg_treasury_liquidity_event_append_only
            ON treasury_liquidity_events;
        DROP FUNCTION prevent_treasury_liquidity_event_mutation();

        ALTER TABLE financial_accounts
            DROP CONSTRAINT ck_financial_account_type,
            ADD CONSTRAINT ck_financial_account_type
                CHECK (account_type IN (
                    'customer_wallet', 'customer_reserved', 'platform_fee_payable',
                    'platform_revenue', 'treasury', 'deposit_clearing',
                    'withdrawal_clearing', 'treasury_bridge_clearing',
                    'treasury_payout_clearing'
                ));

        ALTER TABLE financial_journals
            DROP CONSTRAINT ck_financial_journal_treasury_payout_identity,
            ADD CONSTRAINT ck_financial_journal_treasury_payout_identity
                CHECK (
                    (journal_type IN (
                        'treasury_payout_source', 'treasury_payout_dest'
                    )
                     AND treasury_payout_execution_id IS NOT NULL
                     AND treasury_payout_leg IS NOT NULL
                     AND treasury_payout_network_id IS NOT NULL
                     AND treasury_payout_asset_token_id IS NOT NULL
                     AND treasury_payout_bridge_rate = 1)
                    OR (journal_type NOT IN (
                        'treasury_payout_source', 'treasury_payout_dest'
                    )
                     AND treasury_payout_execution_id IS NULL
                     AND treasury_payout_leg IS NULL
                     AND treasury_payout_network_id IS NULL
                     AND treasury_payout_asset_token_id IS NULL
                     AND treasury_payout_bridge_rate IS NULL)
                ),
            DROP CONSTRAINT ck_financial_journal_treasury_liquidity_event,
            DROP CONSTRAINT ck_financial_journal_reference,
            ADD CONSTRAINT ck_financial_journal_reference
                CHECK (
                    (journal_type = 'settlement'
                     AND operation_id IS NULL
                     AND settlement_id IS NOT NULL)
                    OR (journal_type IN ('deposit', 'deposit_reversal')
                        AND operation_id IS NULL
                        AND settlement_id IS NULL
                        AND deposit_observation_id IS NOT NULL)
                    OR (journal_type IN (
                        'treasury_payout_source', 'treasury_payout_dest'
                    )
                     AND operation_id IS NULL
                     AND settlement_id IS NULL
                     AND deposit_observation_id IS NULL
                     AND treasury_payout_execution_id IS NOT NULL
                     AND treasury_payout_leg IS NOT NULL
                     AND treasury_payout_network_id IS NOT NULL
                     AND treasury_payout_asset_token_id IS NOT NULL
                     AND treasury_payout_bridge_rate = 1
                     AND ((journal_type = 'treasury_payout_source'
                           AND treasury_payout_leg = 'source')
                          OR (journal_type = 'treasury_payout_dest'
                              AND treasury_payout_leg = 'destination')))
                    OR (journal_type NOT IN (
                        'settlement', 'deposit', 'deposit_reversal',
                        'treasury_payout_source', 'treasury_payout_dest'
                    )
                     AND operation_id IS NOT NULL
                     AND settlement_id IS NULL
                     AND deposit_observation_id IS NULL
                     AND treasury_payout_execution_id IS NULL
                     AND treasury_payout_leg IS NULL
                     AND treasury_payout_network_id IS NULL
                     AND treasury_payout_asset_token_id IS NULL
                     AND treasury_payout_bridge_rate IS NULL)
                ),
            DROP CONSTRAINT ck_financial_journal_type,
            ADD CONSTRAINT ck_financial_journal_type
                CHECK (journal_type IN (
                    'reservation', 'accrual', 'release', 'reversal',
                    'settlement', 'deposit', 'deposit_reversal', 'internal_transfer',
                    'withdrawal_reservation', 'withdrawal_release',
                    'withdrawal_settlement', 'treasury_payout_source',
                    'treasury_payout_dest'
                )),
            ALTER COLUMN journal_type TYPE varchar(24),
            DROP CONSTRAINT fk_financial_journal_treasury_liquidity_event,
            DROP COLUMN treasury_liquidity_event_id;

        DROP INDEX uq_treasury_liquidity_balance_event_block;
        DROP INDEX ix_treasury_liquidity_events_position_created;
        DROP INDEX ix_treasury_liquidity_reservations_account_status;
        DROP TABLE treasury_liquidity_events;
        DROP TABLE treasury_liquidity_reservations;
        DROP TABLE treasury_liquidity_positions;
        """
    )
