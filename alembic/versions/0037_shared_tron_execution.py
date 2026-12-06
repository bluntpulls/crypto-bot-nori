"""Persist Treasury TRON execution identity and recovery state.

Revision ID: 0037_shared_tron_execution
Revises: 0036_treasury_tron_guard
"""

from __future__ import annotations

from alembic import op

revision = "0037_shared_tron_execution"
down_revision = "0036_treasury_tron_guard"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE treasury_tron_payout_executions
            ADD COLUMN resource_estimate json,
            ADD COLUMN treasury_sender_address varchar(64),
            ADD COLUMN unsigned_transaction_hash varchar(64),
            ADD COLUMN transaction_id varchar(64),
            ADD COLUMN signed_transaction_hash varchar(64),
            ADD COLUMN signing_request_fingerprint varchar(64),
            ADD COLUMN signer_id varchar(128),
            ADD COLUMN encrypted_signed_transaction text,
            ADD COLUMN broadcast_attempt_count integer NOT NULL DEFAULT 0,
            ADD COLUMN broadcast_status varchar(16),
            ADD COLUMN broadcast_request_hash varchar(64),
            ADD COLUMN broadcast_response_hash varchar(64),
            ADD COLUMN broadcast_started_at timestamptz,
            ADD COLUMN broadcast_finished_at timestamptz,
            ADD COLUMN chain_confirmed_at timestamptz,
            ADD COLUMN bingx_status_code integer,
            ADD COLUMN bingx_last_checked_at timestamptz;

        ALTER TABLE treasury_tron_payout_executions
            DROP CONSTRAINT treasury_tron_payout_executions_status_check,
            ADD CONSTRAINT treasury_tron_payout_executions_status_check
                CHECK (status IN (
                    'awaiting_approval', 'approved', 'blocked', 'cancelled',
                    'expired', 'rejected', 'destination_validating', 'signing',
                    'signed', 'submitted', 'uncertain', 'chain_confirmed',
                    'exchange_pending', 'exchange_chain_confirmed', 'failed',
                    'manual_review'
                )),
            ADD CONSTRAINT ck_treasury_tron_payout_unsigned_hash
                CHECK (unsigned_transaction_hash IS NULL OR
                       unsigned_transaction_hash ~ '^[0-9a-f]{64}$'),
            ADD CONSTRAINT ck_treasury_tron_payout_transaction_id
                CHECK (transaction_id IS NULL OR
                       transaction_id ~ '^[0-9a-f]{64}$'),
            ADD CONSTRAINT ck_treasury_tron_payout_signed_hash
                CHECK (signed_transaction_hash IS NULL OR
                       signed_transaction_hash ~ '^[0-9a-f]{64}$'),
            ADD CONSTRAINT ck_treasury_tron_payout_signed_ciphertext_pair
                CHECK ((encrypted_signed_transaction IS NULL) =
                       (signed_transaction_hash IS NULL)),
            ADD CONSTRAINT ck_treasury_tron_payout_signing_fingerprint
                CHECK (signing_request_fingerprint IS NULL OR
                       signing_request_fingerprint ~ '^[0-9a-f]{64}$'),
            ADD CONSTRAINT ck_treasury_tron_payout_sender_address
                CHECK (treasury_sender_address IS NULL OR
                       length(trim(treasury_sender_address)) > 0),
            ADD CONSTRAINT ck_treasury_tron_payout_signed_identity
                CHECK (
                    (signed_transaction_hash IS NULL AND signer_id IS NULL
                     AND signing_request_fingerprint IS NULL)
                    OR
                    (signed_transaction_hash IS NOT NULL AND signer_id IS NOT NULL
                     AND treasury_sender_address IS NOT NULL
                     AND signing_request_fingerprint IS NOT NULL)
                ),
            ADD CONSTRAINT ck_treasury_tron_payout_broadcast_once
                CHECK (broadcast_attempt_count IN (0, 1)),
            ADD CONSTRAINT ck_treasury_tron_payout_broadcast_state
                CHECK (
                    (broadcast_attempt_count = 0
                     AND broadcast_status IS NULL
                     AND broadcast_request_hash IS NULL
                     AND broadcast_response_hash IS NULL
                     AND broadcast_started_at IS NULL
                     AND broadcast_finished_at IS NULL)
                    OR
                    (broadcast_attempt_count = 1
                     AND broadcast_status IN ('started', 'accepted', 'uncertain')
                     AND broadcast_request_hash ~ '^[0-9a-f]{64}$'
                     AND broadcast_started_at IS NOT NULL
                     AND ((broadcast_status = 'started'
                           AND broadcast_finished_at IS NULL)
                          OR (broadcast_status <> 'started'
                              AND broadcast_finished_at IS NOT NULL)))
                ),
            ADD CONSTRAINT ck_treasury_tron_payout_broadcast_response_hash
                CHECK (broadcast_response_hash IS NULL OR
                       broadcast_response_hash ~ '^[0-9a-f]{64}$'),
            ADD CONSTRAINT ck_treasury_tron_payout_bingx_status
                CHECK (bingx_status_code IS NULL OR bingx_status_code >= 0),
            ADD CONSTRAINT ck_treasury_tron_payout_execution_identity
                CHECK (status NOT IN (
                    'signed', 'submitted', 'chain_confirmed',
                    'exchange_pending', 'exchange_chain_confirmed'
                ) OR (
                    transaction_id IS NOT NULL
                    AND unsigned_transaction_hash IS NOT NULL
                    AND signed_transaction_hash IS NOT NULL
                    AND treasury_sender_address IS NOT NULL
                    AND encrypted_signed_transaction IS NOT NULL
                )),
            ADD CONSTRAINT ck_treasury_tron_payout_chain_confirmation_time
                CHECK (status <> 'chain_confirmed'
                       OR chain_confirmed_at IS NOT NULL);

        CREATE UNIQUE INDEX uq_treasury_tron_payout_txid
            ON treasury_tron_payout_executions (transaction_id)
            WHERE transaction_id IS NOT NULL;
        CREATE INDEX ix_treasury_tron_payout_exchange_reconcile
            ON treasury_tron_payout_executions (status, bingx_last_checked_at)
            WHERE status IN ('chain_confirmed', 'exchange_pending');

        ALTER TABLE treasury_tron_payout_audit_events
            DROP CONSTRAINT treasury_tron_payout_audit_events_from_state_check,
            ADD CONSTRAINT treasury_tron_payout_audit_events_from_state_check
                CHECK (from_state IS NULL OR from_state IN (
                    'awaiting_approval', 'approved', 'blocked', 'cancelled',
                    'expired', 'rejected', 'destination_validating', 'signing',
                    'signed', 'submitted', 'uncertain', 'chain_confirmed',
                    'exchange_pending', 'exchange_chain_confirmed', 'failed',
                    'manual_review'
                )),
            DROP CONSTRAINT treasury_tron_payout_audit_events_to_state_check,
            ADD CONSTRAINT treasury_tron_payout_audit_events_to_state_check
                CHECK (to_state IN (
                    'awaiting_approval', 'approved', 'blocked', 'cancelled',
                    'expired', 'rejected', 'destination_validating', 'signing',
                    'signed', 'submitted', 'uncertain', 'chain_confirmed',
                    'exchange_pending', 'exchange_chain_confirmed', 'failed',
                    'manual_review'
                )),
            DROP CONSTRAINT treasury_tron_payout_audit_events_event_type_check,
            ADD CONSTRAINT treasury_tron_payout_audit_events_event_type_check
                CHECK (event_type IN (
                    'source_registered', 'approval_satisfied', 'approval_revoked',
                    'approval_expired', 'approval_rejected', 'source_cancelled',
                    'execution_blocked', 'destination_validation_started',
                    'destination_validated', 'signing_started', 'signed',
                    'signing_uncertain', 'broadcast_started', 'broadcast_accepted',
                    'broadcast_uncertain', 'chain_confirmed', 'exchange_pending',
                    'exchange_chain_confirmed', 'execution_failed', 'manual_review'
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
                       JOIN treasury_accounts AS treasury
                         ON treasury.id = treasury_intent.treasury_account_id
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
                         AND treasury_intent.network_id = destination.network_id
                         AND treasury_intent.asset_token_id = destination.asset_token_id
                         AND treasury_intent.destination_address = destination.destination_address
                         AND treasury_intent.amount_base_units = payout.amount_base_units
                         AND treasury.address = NEW.treasury_sender_address
                         AND NEW.treasury_sender_address IS NOT NULL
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
                NEW.source_fingerprint, NEW.treasury_sender_address,
                NEW.created_at
            ) IS DISTINCT FROM ROW(
                OLD.id, OLD.fee_payout_id, OLD.treasury_intent_id,
                OLD.source_fingerprint, OLD.treasury_sender_address,
                OLD.created_at
            ) THEN
                RAISE EXCEPTION 'Treasury TRON payout source identity is immutable';
            END IF;
            IF (OLD.unsigned_transaction_hash IS NOT NULL
                AND NEW.unsigned_transaction_hash IS DISTINCT FROM OLD.unsigned_transaction_hash)
               OR (OLD.transaction_id IS NOT NULL
                   AND NEW.transaction_id IS DISTINCT FROM OLD.transaction_id)
               OR (OLD.signed_transaction_hash IS NOT NULL
                   AND NEW.signed_transaction_hash IS DISTINCT FROM OLD.signed_transaction_hash)
               OR (OLD.signing_request_fingerprint IS NOT NULL
                   AND NEW.signing_request_fingerprint
                       IS DISTINCT FROM OLD.signing_request_fingerprint)
               OR (OLD.signer_id IS NOT NULL
                   AND NEW.signer_id IS DISTINCT FROM OLD.signer_id)
               OR (OLD.encrypted_signed_transaction IS NOT NULL
                   AND NEW.encrypted_signed_transaction
                       IS DISTINCT FROM OLD.encrypted_signed_transaction)
               OR NEW.broadcast_attempt_count < OLD.broadcast_attempt_count THEN
                RAISE EXCEPTION 'Treasury TRON transaction identity is immutable';
            END IF;
            IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
                (OLD.status = 'awaiting_approval'
                    AND NEW.status IN ('approved', 'blocked', 'cancelled',
                                       'expired', 'rejected', 'manual_review'))
                OR (OLD.status = 'approved'
                    AND NEW.status IN ('awaiting_approval', 'blocked',
                                       'cancelled', 'destination_validating',
                                       'signing', 'manual_review'))
                OR (OLD.status = 'destination_validating'
                    AND NEW.status IN ('signing', 'approved', 'manual_review'))
                OR (OLD.status = 'signing'
                    AND NEW.status IN ('signed', 'uncertain', 'manual_review'))
                OR (OLD.status = 'signed'
                    AND NEW.status IN ('submitted', 'manual_review'))
                OR (OLD.status = 'submitted'
                    AND NEW.status IN ('uncertain', 'chain_confirmed',
                                       'failed', 'manual_review'))
                OR (OLD.status = 'uncertain'
                    AND NEW.status IN ('chain_confirmed', 'failed', 'manual_review'))
                OR (OLD.status = 'chain_confirmed'
                    AND NEW.status = 'exchange_pending')
                OR (OLD.status = 'exchange_pending'
                    AND NEW.status IN ('exchange_chain_confirmed', 'manual_review'))
                OR (OLD.status IN ('expired', 'rejected')
                    AND NEW.status = 'cancelled')
                OR (OLD.status = 'blocked'
                    AND NEW.status = 'manual_review')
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
                OR (NEW.event_type = 'destination_validation_started'
                    AND NEW.from_state = 'approved'
                    AND NEW.to_state = 'destination_validating')
                OR (NEW.event_type = 'destination_validated'
                    AND NEW.from_state = 'destination_validating'
                    AND NEW.to_state = 'signing')
                OR (NEW.event_type = 'signing_started'
                    AND NEW.from_state = 'approved'
                    AND NEW.to_state = 'signing')
                OR (NEW.event_type = 'signed'
                    AND NEW.from_state = 'signing'
                    AND NEW.to_state = 'signed')
                OR (NEW.event_type = 'signing_uncertain'
                    AND NEW.from_state = 'signing'
                    AND NEW.to_state = 'uncertain')
                OR (NEW.event_type = 'broadcast_started'
                    AND NEW.from_state = 'signed'
                    AND NEW.to_state = 'submitted')
                OR (NEW.event_type = 'broadcast_accepted'
                    AND NEW.from_state = 'submitted'
                    AND NEW.to_state = 'submitted')
                OR (NEW.event_type = 'broadcast_uncertain'
                    AND NEW.from_state = 'submitted'
                    AND NEW.to_state = 'uncertain')
                OR (NEW.event_type = 'chain_confirmed'
                    AND NEW.from_state IN ('submitted', 'uncertain')
                    AND NEW.to_state = 'chain_confirmed')
                OR (NEW.event_type = 'exchange_pending'
                    AND NEW.from_state = 'chain_confirmed'
                    AND NEW.to_state = 'exchange_pending')
                OR (NEW.event_type = 'exchange_chain_confirmed'
                    AND NEW.from_state = 'exchange_pending'
                    AND NEW.to_state = 'exchange_chain_confirmed')
                OR (NEW.event_type = 'execution_failed'
                    AND NEW.from_state IN ('submitted', 'uncertain')
                    AND NEW.to_state = 'failed')
                OR (NEW.event_type = 'manual_review'
                    AND NEW.to_state = 'manual_review')
            ) THEN
                RAISE EXCEPTION
                    'Treasury TRON payout audit event does not match its transition';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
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
            ADD COLUMN treasury_payout_execution_id uuid,
            ADD COLUMN treasury_payout_leg varchar(16),
            ADD COLUMN treasury_payout_network_id integer,
            ADD COLUMN treasury_payout_asset_token_id integer,
            ADD COLUMN treasury_payout_bridge_rate numeric(18, 9);

        ALTER TABLE financial_journals
            DROP CONSTRAINT ck_financial_journal_type,
            ADD CONSTRAINT ck_financial_journal_type
                CHECK (journal_type IN (
                    'reservation', 'accrual', 'release', 'reversal',
                    'settlement', 'deposit', 'deposit_reversal', 'internal_transfer',
                    'withdrawal_reservation', 'withdrawal_release',
                    'withdrawal_settlement', 'treasury_payout_source',
                    'treasury_payout_dest'
                )),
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
                    ) AND operation_id IS NULL
                       AND settlement_id IS NULL
                       AND deposit_observation_id IS NULL
                       AND treasury_payout_execution_id IS NOT NULL)
                    OR (journal_type NOT IN (
                        'settlement', 'deposit', 'deposit_reversal',
                        'treasury_payout_source', 'treasury_payout_dest'
                    ) AND operation_id IS NOT NULL
                       AND settlement_id IS NULL
                       AND deposit_observation_id IS NULL
                       AND treasury_payout_execution_id IS NULL)
                ),
            ADD CONSTRAINT ck_financial_journal_treasury_payout_identity
                CHECK (
                    (journal_type IN (
                        'treasury_payout_source', 'treasury_payout_dest'
                    )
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
                        'treasury_payout_source', 'treasury_payout_dest'
                    )
                     AND treasury_payout_execution_id IS NULL
                     AND treasury_payout_leg IS NULL
                     AND treasury_payout_network_id IS NULL
                     AND treasury_payout_asset_token_id IS NULL
                     AND treasury_payout_bridge_rate IS NULL)
                );

        ALTER TABLE financial_journals
            ADD CONSTRAINT fk_financial_journal_treasury_payout_execution
                FOREIGN KEY (treasury_payout_execution_id)
                REFERENCES treasury_tron_payout_executions(id) ON DELETE RESTRICT,
            ADD CONSTRAINT fk_financial_journal_treasury_payout_asset
                FOREIGN KEY (treasury_payout_asset_token_id, treasury_payout_network_id)
                REFERENCES supported_tokens(id, network_id) ON DELETE RESTRICT,
            ADD CONSTRAINT uq_financial_journal_treasury_payout_leg
                UNIQUE (treasury_payout_execution_id, treasury_payout_leg);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM treasury_tron_payout_executions
                WHERE status NOT IN (
                    'awaiting_approval', 'approved', 'blocked', 'cancelled',
                    'expired', 'rejected', 'manual_review'
                )
                   OR transaction_id IS NOT NULL
                   OR signed_transaction_hash IS NOT NULL
                   OR treasury_sender_address IS NOT NULL
                   OR broadcast_attempt_count <> 0
            ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while Treasury TRON execution data exists';
            END IF;
            IF EXISTS (
                SELECT 1
                FROM treasury_tron_payout_audit_events
                WHERE event_type NOT IN (
                    'source_registered', 'approval_satisfied', 'approval_revoked',
                    'approval_expired', 'approval_rejected', 'source_cancelled',
                    'execution_blocked'
                )
            ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while Treasury TRON execution audit records exist';
            END IF;
            IF EXISTS (
                SELECT 1
                FROM financial_journals
                WHERE treasury_payout_execution_id IS NOT NULL
            ) OR EXISTS (
                SELECT 1
                FROM financial_accounts
                WHERE account_type IN (
                    'treasury_bridge_clearing', 'treasury_payout_clearing'
                )
            ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while Treasury payout accounting records exist';
            END IF;
        END;
        $$;

        DROP INDEX uq_treasury_tron_payout_txid;
        DROP INDEX ix_treasury_tron_payout_exchange_reconcile;

        ALTER TABLE treasury_tron_payout_executions
            DROP CONSTRAINT ck_treasury_tron_payout_unsigned_hash,
            DROP CONSTRAINT ck_treasury_tron_payout_transaction_id,
            DROP CONSTRAINT ck_treasury_tron_payout_signed_hash,
            DROP CONSTRAINT ck_treasury_tron_payout_signed_ciphertext_pair,
            DROP CONSTRAINT ck_treasury_tron_payout_signing_fingerprint,
            DROP CONSTRAINT ck_treasury_tron_payout_sender_address,
            DROP CONSTRAINT ck_treasury_tron_payout_signed_identity,
            DROP CONSTRAINT ck_treasury_tron_payout_broadcast_once,
            DROP CONSTRAINT ck_treasury_tron_payout_broadcast_state,
            DROP CONSTRAINT ck_treasury_tron_payout_broadcast_response_hash,
            DROP CONSTRAINT ck_treasury_tron_payout_bingx_status,
            DROP CONSTRAINT ck_treasury_tron_payout_execution_identity,
            DROP CONSTRAINT ck_treasury_tron_payout_chain_confirmation_time,
            DROP CONSTRAINT treasury_tron_payout_executions_status_check;
        ALTER TABLE treasury_tron_payout_executions
            ADD CONSTRAINT treasury_tron_payout_executions_status_check
                CHECK (status IN (
                    'awaiting_approval', 'approved', 'blocked',
                    'cancelled', 'expired', 'rejected', 'manual_review'
                ));

        ALTER TABLE treasury_tron_payout_audit_events
            DROP CONSTRAINT treasury_tron_payout_audit_events_from_state_check,
            ADD CONSTRAINT treasury_tron_payout_audit_events_from_state_check
                CHECK (from_state IS NULL OR from_state IN (
                    'awaiting_approval', 'approved', 'blocked', 'cancelled',
                    'expired', 'rejected', 'manual_review'
                )),
            DROP CONSTRAINT treasury_tron_payout_audit_events_to_state_check,
            ADD CONSTRAINT treasury_tron_payout_audit_events_to_state_check
                CHECK (to_state IN (
                    'awaiting_approval', 'approved', 'blocked', 'cancelled',
                    'expired', 'rejected', 'manual_review'
                )),
            DROP CONSTRAINT treasury_tron_payout_audit_events_event_type_check,
            ADD CONSTRAINT treasury_tron_payout_audit_events_event_type_check
                CHECK (event_type IN (
                    'source_registered', 'approval_satisfied', 'approval_revoked',
                    'approval_expired', 'approval_rejected', 'source_cancelled',
                    'execution_blocked'
                ));

        ALTER TABLE treasury_tron_payout_executions
            DROP COLUMN resource_estimate,
            DROP COLUMN treasury_sender_address,
            DROP COLUMN unsigned_transaction_hash,
            DROP COLUMN transaction_id,
            DROP COLUMN signed_transaction_hash,
            DROP COLUMN signing_request_fingerprint,
            DROP COLUMN signer_id,
            DROP COLUMN encrypted_signed_transaction,
            DROP COLUMN broadcast_attempt_count,
            DROP COLUMN broadcast_status,
            DROP COLUMN broadcast_request_hash,
            DROP COLUMN broadcast_response_hash,
            DROP COLUMN broadcast_started_at,
            DROP COLUMN broadcast_finished_at,
            DROP COLUMN chain_confirmed_at,
            DROP COLUMN bingx_status_code,
            DROP COLUMN bingx_last_checked_at;

        ALTER TABLE financial_journals
            DROP CONSTRAINT uq_financial_journal_treasury_payout_leg,
            DROP CONSTRAINT fk_financial_journal_treasury_payout_asset,
            DROP CONSTRAINT fk_financial_journal_treasury_payout_execution,
            DROP CONSTRAINT ck_financial_journal_treasury_payout_identity,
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
                    OR (journal_type NOT IN (
                        'settlement', 'deposit', 'deposit_reversal'
                    ) AND operation_id IS NOT NULL
                       AND settlement_id IS NULL
                       AND deposit_observation_id IS NULL)
                ),
            DROP CONSTRAINT ck_financial_journal_type,
            ADD CONSTRAINT ck_financial_journal_type
                CHECK (journal_type IN (
                    'reservation', 'accrual', 'release', 'reversal',
                    'settlement', 'deposit', 'deposit_reversal', 'internal_transfer',
                    'withdrawal_reservation', 'withdrawal_release',
                    'withdrawal_settlement'
                ));
        ALTER TABLE financial_journals
            DROP COLUMN treasury_payout_execution_id,
            DROP COLUMN treasury_payout_leg,
            DROP COLUMN treasury_payout_network_id,
            DROP COLUMN treasury_payout_asset_token_id,
            DROP COLUMN treasury_payout_bridge_rate;
        ALTER TABLE financial_accounts
            DROP CONSTRAINT ck_financial_account_type,
            ADD CONSTRAINT ck_financial_account_type
                CHECK (account_type IN (
                    'customer_wallet', 'customer_reserved', 'platform_fee_payable',
                    'platform_revenue', 'treasury', 'deposit_clearing',
                    'withdrawal_clearing'
                ));
        """
    )
