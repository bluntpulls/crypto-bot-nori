"""Harden Treasury TRON payout approvals and terminal states.

Revision ID: 0036_treasury_tron_guard
Revises: 0035_treasury_tron_payout
"""

from __future__ import annotations

from alembic import op

revision = "0036_treasury_tron_guard"
down_revision = "0035_treasury_tron_payout"
branch_labels = None
depends_on = None


_PAYOUT_FUNCTIONS = """
CREATE OR REPLACE FUNCTION guard_treasury_tron_payout_execution() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'awaiting_approval'
           OR NOT EXISTS (
               SELECT 1
               FROM fee_payouts AS payout
               JOIN fee_payout_outbox AS outbox
                 ON outbox.payout_id = payout.id
               JOIN treasury_settlement_intents AS treasury_intent
                 ON treasury_intent.id = NEW.treasury_intent_id
               JOIN bingx_payout_destination_versions AS destination
                 ON destination.id = payout.destination_version_id
               JOIN supported_networks AS network
                 ON network.id = destination.network_id
               JOIN supported_tokens AS token
                 ON token.id = destination.asset_token_id
                AND token.network_id = destination.network_id
               WHERE payout.id = NEW.fee_payout_id
                 AND payout.status = 'queued'
                 AND payout.intent_fingerprint IS NOT NULL
                 AND outbox.status = 'blocked'
                 AND destination.status = 'active'
                 AND destination.exchange = 'bingx'
                 AND treasury_intent.status = 'awaiting_approval'
                 AND treasury_intent.expires_at > statement_timestamp()
                 AND treasury_intent.expires_at
                     <= treasury_intent.created_at + interval '24 hours'
                 AND treasury_intent.estimated_network_fee <> 'NaN'::numeric
                 AND treasury_intent.network_id = destination.network_id
                 AND treasury_intent.asset_token_id = destination.asset_token_id
                 AND treasury_intent.destination_address = destination.destination_address
                 AND treasury_intent.amount_base_units = payout.amount_base_units
                 AND network.key = 'tron_mainnet'
                 AND network.is_active IS FALSE
                 AND token.symbol = 'USDT'
                 AND token.kind = 'trc20'
                 AND token.decimals = 6
                 AND token.contract_address = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'
                 AND token.is_active IS FALSE
           ) THEN
            RAISE EXCEPTION
                'Treasury TRON payout must bind to an awaiting, blocked Mainnet payout';
        END IF;
        RETURN NEW;
    END IF;

    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Treasury TRON payout execution history is immutable';
    END IF;
    IF ROW(
        NEW.id, NEW.fee_payout_id, NEW.treasury_intent_id,
        NEW.source_fingerprint, NEW.created_at
    ) IS DISTINCT FROM ROW(
        OLD.id, OLD.fee_payout_id, OLD.treasury_intent_id,
        OLD.source_fingerprint, OLD.created_at
    ) THEN
        RAISE EXCEPTION 'Treasury TRON payout source identity is immutable';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
        (OLD.status = 'awaiting_approval'
            AND NEW.status IN ('approved', 'blocked', 'cancelled',
                               'expired', 'rejected', 'manual_review'))
        OR (OLD.status = 'approved'
            AND NEW.status IN ('awaiting_approval', 'blocked',
                               'cancelled', 'manual_review'))
        OR (OLD.status IN ('expired', 'rejected')
            AND NEW.status = 'cancelled')
        OR (OLD.status = 'blocked' AND NEW.status = 'manual_review')
    ) THEN
        RAISE EXCEPTION 'Invalid Treasury TRON payout state transition';
    END IF;
    IF NEW.status = 'approved'
       AND NOT EXISTS (
           SELECT 1
           FROM treasury_settlement_intents AS intent
           JOIN treasury_approval_policies AS policy
             ON policy.treasury_account_id = intent.treasury_account_id
            AND policy.status = 'active'
           WHERE intent.id = NEW.treasury_intent_id
             AND intent.status = 'approved'
             AND (
                 NOT policy.requires_two_approvers
                 OR intent.owner_identity NOT IN (
                     SELECT approval.actor_identity
                     FROM treasury_settlement_approvals AS approval
                     WHERE approval.intent_id = intent.id
                       AND approval.status = 'granted'
                       AND approval.revoked_at IS NULL
                       AND approval.approval_expires_at > statement_timestamp()
                       AND approval.intent_fingerprint = intent.intent_fingerprint
                 )
             )
             AND (
                 SELECT count(DISTINCT approval.actor_identity)
                 FROM treasury_settlement_approvals AS approval
                 WHERE approval.intent_id = intent.id
                   AND approval.status = 'granted'
                   AND approval.revoked_at IS NULL
                   AND approval.approval_expires_at > statement_timestamp()
                   AND approval.intent_fingerprint = intent.intent_fingerprint
             ) >= 2
       ) THEN
        RAISE EXCEPTION
            'Treasury payout approval requires two current distinct approvals';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION guard_treasury_tron_payout_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Treasury TRON payout audit history is append-only';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM treasury_tron_payout_executions AS execution
        WHERE execution.id = NEW.execution_id
    ) THEN
        RAISE EXCEPTION 'Treasury TRON payout source was not found';
    END IF;
    IF NOT (
        (NEW.event_type = 'source_registered'
            AND NEW.from_state IS NULL
            AND NEW.to_state = 'awaiting_approval')
        OR (NEW.event_type = 'approval_satisfied'
            AND NEW.from_state = 'awaiting_approval'
            AND NEW.to_state = 'approved')
        OR (NEW.event_type = 'approval_revoked'
            AND NEW.from_state = 'approved'
            AND NEW.to_state = 'awaiting_approval')
        OR (NEW.event_type = 'approval_expired'
            AND NEW.from_state = 'awaiting_approval'
            AND NEW.to_state = 'expired')
        OR (NEW.event_type = 'approval_rejected'
            AND NEW.from_state = 'awaiting_approval'
            AND NEW.to_state = 'rejected')
        OR (NEW.event_type = 'source_cancelled'
            AND NEW.from_state IN (
                'awaiting_approval', 'approved', 'expired', 'rejected'
            )
            AND NEW.to_state = 'cancelled')
        OR (NEW.event_type = 'execution_blocked'
            AND NEW.to_state = 'blocked')
    ) THEN
        RAISE EXCEPTION
            'Treasury TRON payout audit event does not match its transition';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION validate_treasury_testnet_identity() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    network_key text;
    network_family text;
    chain_id integer;
    is_testnet boolean;
    network_is_active boolean;
    token_symbol text;
    token_kind text;
    token_contract text;
    token_decimals integer;
    token_is_active boolean;
BEGIN
    SELECT network.key, network.network_family, network.chain_id,
           network.is_testnet, network.is_active
    INTO network_key, network_family, chain_id, is_testnet, network_is_active
    FROM supported_networks AS network
    WHERE network.id = NEW.network_id;

    IF TG_TABLE_NAME = 'treasury_approval_policies'
       AND network_key = 'tron_mainnet' THEN
        SELECT token.symbol, token.kind, token.contract_address,
               token.decimals, token.is_active
        INTO token_symbol, token_kind, token_contract, token_decimals,
             token_is_active
        FROM supported_tokens AS token
        WHERE token.id = NEW.asset_token_id
          AND token.network_id = NEW.network_id;

        IF network_family = 'tron'
           AND chain_id IS NULL
           AND is_testnet IS FALSE
           AND network_is_active IS FALSE
           AND token_symbol = 'USDT'
           AND token_kind = 'trc20'
           AND token_contract = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'
           AND token_decimals = 6
           AND token_is_active IS FALSE THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION
            'Treasury Mainnet policy metadata requires inactive official USDT';
    END IF;

    IF is_testnet IS NOT TRUE
       OR NOT (
           (network_key = 'ethereum'
            AND network_family = 'evm'
            AND chain_id = 11155111)
           OR (network_key = 'solana'
               AND network_family = 'solana'
               AND chain_id = 103)
           OR (network_key = 'tron_shasta'
               AND network_family = 'tron'
               AND chain_id IS NULL)
       ) THEN
        RAISE EXCEPTION
            'Treasury policy requires an approved testnet or inactive Mainnet USDT';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE treasury_tron_payout_executions
            DROP CONSTRAINT treasury_tron_payout_executions_status_check;
        ALTER TABLE treasury_tron_payout_executions
            ADD CONSTRAINT treasury_tron_payout_executions_status_check
            CHECK (status IN (
                'awaiting_approval', 'approved', 'blocked', 'cancelled',
                'expired', 'rejected', 'manual_review'
            ));

        ALTER TABLE treasury_tron_payout_audit_events
            DROP CONSTRAINT treasury_tron_payout_audit_events_from_state_check;
        ALTER TABLE treasury_tron_payout_audit_events
            ADD CONSTRAINT treasury_tron_payout_audit_events_from_state_check
            CHECK (from_state IS NULL OR from_state IN (
                'awaiting_approval', 'approved', 'blocked', 'cancelled',
                'expired', 'rejected', 'manual_review'
            ));
        ALTER TABLE treasury_tron_payout_audit_events
            DROP CONSTRAINT treasury_tron_payout_audit_events_to_state_check;
        ALTER TABLE treasury_tron_payout_audit_events
            ADD CONSTRAINT treasury_tron_payout_audit_events_to_state_check
            CHECK (to_state IN (
                'awaiting_approval', 'approved', 'blocked', 'cancelled',
                'expired', 'rejected', 'manual_review'
            ));
        ALTER TABLE treasury_tron_payout_audit_events
            DROP CONSTRAINT treasury_tron_payout_audit_events_event_type_check;
        ALTER TABLE treasury_tron_payout_audit_events
            ADD CONSTRAINT treasury_tron_payout_audit_events_event_type_check
            CHECK (event_type IN (
                'source_registered', 'approval_satisfied', 'approval_revoked',
                'approval_expired', 'approval_rejected', 'source_cancelled',
                'execution_blocked'
            ));
        """
    )
    op.execute(_PAYOUT_FUNCTIONS)


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM treasury_tron_payout_executions
                WHERE status = 'rejected'
            ) OR EXISTS (
                SELECT 1 FROM treasury_tron_payout_audit_events
                WHERE event_type = 'approval_rejected'
            ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while rejected Treasury TRON payouts exist';
            END IF;
            IF EXISTS (
                SELECT 1
                FROM treasury_approval_policies AS policy
                JOIN supported_networks AS network
                  ON network.id = policy.network_id
                WHERE network.key = 'tron_mainnet'
            ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while Mainnet Treasury policy metadata exists';
            END IF;
        END;
        $$;

        ALTER TABLE treasury_tron_payout_executions
            DROP CONSTRAINT treasury_tron_payout_executions_status_check;
        ALTER TABLE treasury_tron_payout_executions
            ADD CONSTRAINT treasury_tron_payout_executions_status_check
            CHECK (status IN (
                'awaiting_approval', 'approved', 'blocked', 'cancelled',
                'expired', 'manual_review'
            ));

        ALTER TABLE treasury_tron_payout_audit_events
            DROP CONSTRAINT treasury_tron_payout_audit_events_from_state_check;
        ALTER TABLE treasury_tron_payout_audit_events
            ADD CONSTRAINT treasury_tron_payout_audit_events_from_state_check
            CHECK (from_state IS NULL OR from_state IN (
                'awaiting_approval', 'approved', 'blocked', 'cancelled',
                'expired', 'manual_review'
            ));
        ALTER TABLE treasury_tron_payout_audit_events
            DROP CONSTRAINT treasury_tron_payout_audit_events_to_state_check;
        ALTER TABLE treasury_tron_payout_audit_events
            ADD CONSTRAINT treasury_tron_payout_audit_events_to_state_check
            CHECK (to_state IN (
                'awaiting_approval', 'approved', 'blocked', 'cancelled',
                'expired', 'manual_review'
            ));
        ALTER TABLE treasury_tron_payout_audit_events
            DROP CONSTRAINT treasury_tron_payout_audit_events_event_type_check;
        ALTER TABLE treasury_tron_payout_audit_events
            ADD CONSTRAINT treasury_tron_payout_audit_events_event_type_check
            CHECK (event_type IN (
                'source_registered', 'approval_satisfied', 'approval_revoked',
                'approval_expired', 'source_cancelled', 'execution_blocked'
            ));
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION guard_treasury_tron_payout_execution() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'awaiting_approval'
                   OR NOT EXISTS (
                       SELECT 1
                       FROM fee_payouts AS payout
                       JOIN fee_payout_outbox AS outbox
                         ON outbox.payout_id = payout.id
                       JOIN treasury_settlement_intents AS treasury_intent
                         ON treasury_intent.id = NEW.treasury_intent_id
                       JOIN bingx_payout_destination_versions AS destination
                         ON destination.id = payout.destination_version_id
                       JOIN supported_networks AS network
                         ON network.id = destination.network_id
                       JOIN supported_tokens AS token
                         ON token.id = destination.asset_token_id
                        AND token.network_id = destination.network_id
                       WHERE payout.id = NEW.fee_payout_id
                         AND payout.status = 'queued'
                         AND payout.intent_fingerprint IS NOT NULL
                         AND outbox.status = 'blocked'
                         AND destination.status = 'active'
                         AND destination.exchange = 'bingx'
                         AND treasury_intent.status = 'awaiting_approval'
                         AND treasury_intent.network_id = destination.network_id
                         AND treasury_intent.asset_token_id = destination.asset_token_id
                         AND treasury_intent.destination_address = destination.destination_address
                         AND treasury_intent.amount_base_units = payout.amount_base_units
                         AND network.key = 'tron_mainnet'
                         AND network.is_active IS FALSE
                         AND token.symbol = 'USDT'
                         AND token.kind = 'trc20'
                         AND token.decimals = 6
                         AND token.contract_address = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'
                         AND token.is_active IS FALSE
                   ) THEN
                    RAISE EXCEPTION
                        'Treasury TRON payout must bind to an awaiting, blocked Mainnet payout';
                END IF;
                RETURN NEW;
            END IF;
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury TRON payout execution history is immutable';
            END IF;
            IF ROW(
                NEW.id, NEW.fee_payout_id, NEW.treasury_intent_id,
                NEW.source_fingerprint, NEW.created_at
            ) IS DISTINCT FROM ROW(
                OLD.id, OLD.fee_payout_id, OLD.treasury_intent_id,
                OLD.source_fingerprint, OLD.created_at
            ) THEN
                RAISE EXCEPTION 'Treasury TRON payout source identity is immutable';
            END IF;
            IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
                (OLD.status = 'awaiting_approval'
                    AND NEW.status IN ('approved', 'blocked', 'cancelled',
                                       'expired', 'manual_review'))
                OR (OLD.status = 'approved'
                    AND NEW.status IN ('awaiting_approval', 'blocked',
                                       'cancelled', 'manual_review'))
                OR (OLD.status = 'expired' AND NEW.status = 'cancelled')
                OR (OLD.status = 'blocked' AND NEW.status = 'manual_review')
            ) THEN
                RAISE EXCEPTION 'Invalid Treasury TRON payout state transition';
            END IF;
            IF NEW.status = 'approved'
               AND NOT EXISTS (
                   SELECT 1
                   FROM treasury_settlement_intents AS intent
                   JOIN treasury_approval_policies AS policy
                     ON policy.treasury_account_id = intent.treasury_account_id
                    AND policy.status = 'active'
                   WHERE intent.id = NEW.treasury_intent_id
                     AND intent.status = 'approved'
                     AND (
                         (NOT policy.requires_two_approvers AND EXISTS (
                             SELECT 1
                             FROM treasury_settlement_approvals AS approval
                             WHERE approval.intent_id = intent.id
                               AND approval.status = 'granted'
                               AND approval.revoked_at IS NULL
                               AND approval.approval_expires_at > statement_timestamp()
                               AND approval.intent_fingerprint = intent.intent_fingerprint
                         ))
                         OR (
                             policy.requires_two_approvers
                             AND intent.owner_identity NOT IN (
                                 SELECT approval.actor_identity
                                 FROM treasury_settlement_approvals AS approval
                                 WHERE approval.intent_id = intent.id
                                   AND approval.status = 'granted'
                                   AND approval.revoked_at IS NULL
                                   AND approval.approval_expires_at > statement_timestamp()
                                   AND approval.intent_fingerprint = intent.intent_fingerprint
                             )
                             AND (
                                 SELECT count(DISTINCT approval.actor_identity)
                                 FROM treasury_settlement_approvals AS approval
                                 WHERE approval.intent_id = intent.id
                                   AND approval.status = 'granted'
                                   AND approval.revoked_at IS NULL
                                   AND approval.approval_expires_at > statement_timestamp()
                                   AND approval.intent_fingerprint = intent.intent_fingerprint
                             ) >= 2
                         )
                     )
               ) THEN
                RAISE EXCEPTION
                    'Treasury payout approval requires current Treasury approvals';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE OR REPLACE FUNCTION guard_treasury_tron_payout_audit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Treasury TRON payout audit history is append-only';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM treasury_tron_payout_executions AS execution
                WHERE execution.id = NEW.execution_id
            ) THEN
                RAISE EXCEPTION 'Treasury TRON payout source was not found';
            END IF;
            IF NOT (
                (NEW.event_type = 'source_registered'
                    AND NEW.from_state IS NULL
                    AND NEW.to_state = 'awaiting_approval')
                OR (NEW.event_type = 'approval_satisfied'
                    AND NEW.from_state = 'awaiting_approval'
                    AND NEW.to_state = 'approved')
                OR (NEW.event_type = 'approval_revoked'
                    AND NEW.from_state = 'approved'
                    AND NEW.to_state = 'awaiting_approval')
                OR (NEW.event_type = 'approval_expired'
                    AND NEW.from_state = 'awaiting_approval'
                    AND NEW.to_state = 'expired')
                OR (NEW.event_type = 'source_cancelled'
                    AND NEW.from_state IN ('awaiting_approval', 'approved', 'expired')
                    AND NEW.to_state = 'cancelled')
                OR (NEW.event_type = 'execution_blocked'
                    AND NEW.to_state = 'blocked')
            ) THEN
                RAISE EXCEPTION
                    'Treasury TRON payout audit event does not match its transition';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE OR REPLACE FUNCTION validate_treasury_testnet_identity() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            network_key text;
            network_family text;
            chain_id integer;
            is_testnet boolean;
        BEGIN
            SELECT network.key, network.network_family, network.chain_id,
                   network.is_testnet
            INTO network_key, network_family, chain_id, is_testnet
            FROM supported_networks AS network
            WHERE network.id = NEW.network_id;

            IF is_testnet IS NOT TRUE
               OR NOT (
                   (network_key = 'ethereum'
                    AND network_family = 'evm'
                    AND chain_id = 11155111)
                   OR (network_key = 'solana'
                       AND network_family = 'solana'
                       AND chain_id = 103)
                   OR (network_key = 'tron_shasta'
                       AND network_family = 'tron'
                       AND chain_id IS NULL)
               ) THEN
                RAISE EXCEPTION
                    'Treasury custody is restricted to approved testnets';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
