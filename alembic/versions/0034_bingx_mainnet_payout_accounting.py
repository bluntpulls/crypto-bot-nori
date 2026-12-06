"""Allow separately approved, inactive TRON Mainnet BingX payout intents.

Revision ID: 0034_bingx_payout
Revises: 0033_tron_withdrawal_approval_guards
"""

from __future__ import annotations

from alembic import op

revision = "0034_bingx_payout"
down_revision = "0033_tron_withdrawal_approval"
branch_labels = None
depends_on = None


_DESTINATION_VERSION_GUARD = """
CREATE OR REPLACE FUNCTION guard_bingx_payout_destination_version() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    valid_approvals integer;
    distinct_approvers integer;
    expected_network text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'BingX payout destination versions are immutable';
    END IF;
    IF ROW(
        NEW.id, NEW.exchange, NEW.network_id, NEW.asset_token_id,
        NEW.version_number, NEW.destination_address, NEW.address_fingerprint,
        NEW.verification_evidence_hash, NEW.verified_by, NEW.verified_at,
        NEW.proposed_by_telegram_id, NEW.proposed_at,
        NEW.registration_idempotency_key, NEW.created_at
    ) IS DISTINCT FROM ROW(
        OLD.id, OLD.exchange, OLD.network_id, OLD.asset_token_id,
        OLD.version_number, OLD.destination_address, OLD.address_fingerprint,
        OLD.verification_evidence_hash, OLD.verified_by, OLD.verified_at,
        OLD.proposed_by_telegram_id, OLD.proposed_at,
        OLD.registration_idempotency_key, OLD.created_at
    ) THEN
        RAISE EXCEPTION 'BingX payout destination identity is immutable';
    END IF;
    IF OLD.status = 'retired'
       AND ROW(NEW.retired_at, NEW.retired_by, NEW.retirement_reason)
       IS DISTINCT FROM ROW(OLD.retired_at, OLD.retired_by, OLD.retirement_reason) THEN
        RAISE EXCEPTION 'Retired destination history is immutable';
    END IF;

    IF NEW.status = OLD.status THEN
        RETURN NEW;
    END IF;

    IF OLD.status = 'pending_approval' AND NEW.status = 'active' THEN
        SELECT key INTO expected_network
        FROM supported_networks
        WHERE id = NEW.network_id;
        SELECT count(*), count(DISTINCT approval.approver_telegram_id)
        INTO valid_approvals, distinct_approvers
        FROM bingx_payout_destination_approvals AS approval
        WHERE approval.destination_version_id = NEW.id
          AND approval.address_fingerprint = NEW.address_fingerprint
          AND approval.confirmed_asset = 'USDT'
          AND approval.confirmed_network = expected_network
          AND approval.evidence_source = 'bingx_official_ui'
          AND approval.approved_at <= statement_timestamp()
          AND approval.expires_at > statement_timestamp()
          AND NOT EXISTS (
              SELECT 1
              FROM bingx_payout_destination_approval_events AS event
              WHERE event.approval_id = approval.id
          );
        IF valid_approvals <> 2 OR distinct_approvers <> 2 THEN
            RAISE EXCEPTION 'Destination activation requires two current distinct approvals';
        END IF;
        IF NOT EXISTS (
            SELECT 1
            FROM bingx_payout_destination_approvals AS approval
            WHERE approval.destination_version_id = NEW.id
              AND approval.address_fingerprint = NEW.address_fingerprint
              AND approval.confirmed_network = expected_network
              AND approval.approval_role = 'proposer'
              AND approval.approved_at <= statement_timestamp()
              AND approval.expires_at > statement_timestamp()
              AND NOT EXISTS (
                  SELECT 1
                  FROM bingx_payout_destination_approval_events AS event
                  WHERE event.approval_id = approval.id
              )
        ) OR NOT EXISTS (
            SELECT 1
            FROM bingx_payout_destination_approvals AS approval
            WHERE approval.destination_version_id = NEW.id
              AND approval.address_fingerprint = NEW.address_fingerprint
              AND approval.confirmed_network = expected_network
              AND approval.approval_role = 'reviewer'
              AND approval.approved_at <= statement_timestamp()
              AND approval.expires_at > statement_timestamp()
              AND NOT EXISTS (
                  SELECT 1
                  FROM bingx_payout_destination_approval_events AS event
                  WHERE event.approval_id = approval.id
              )
        ) THEN
            RAISE EXCEPTION 'Destination activation requires a proposer and reviewer';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.status = 'active' AND NEW.status = 'suspended' THEN
        IF NOT EXISTS (
            SELECT 1 FROM bingx_payout_destination_approval_events AS event
            WHERE event.destination_version_id = OLD.id
        ) THEN
            RAISE EXCEPTION 'An active destination may only be suspended after an approval event';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.status = 'pending_approval' AND NEW.status = 'suspended' THEN
        IF NOT EXISTS (
            SELECT 1 FROM bingx_payout_destination_approval_events AS event
            WHERE event.destination_version_id = OLD.id
        ) THEN
            RAISE EXCEPTION 'A pending destination may only be suspended after an approval event';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.status IN ('active', 'pending_approval', 'suspended', 'unverified')
       AND NEW.status = 'retired'
       AND NEW.retired_at IS NOT NULL
       AND NEW.retired_by IS NOT NULL
       AND length(trim(NEW.retirement_reason)) > 0
       AND OLD.retired_at IS NULL
       AND OLD.retired_by IS NULL
       AND OLD.retirement_reason IS NULL THEN
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'Invalid BingX payout destination state transition';
END;
$$;
"""

_DESTINATION_INSERT_GUARD = """
CREATE OR REPLACE FUNCTION guard_bingx_payout_destination_insert() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    network_family text;
    network_key text;
    chain_id integer;
    network_is_testnet boolean;
    network_is_active boolean;
    token_symbol text;
    token_kind text;
    token_decimals integer;
    token_contract text;
    token_is_active boolean;
BEGIN
    IF NEW.status <> 'pending_approval'
       OR NEW.exchange <> 'bingx'
       OR NEW.proposed_by_telegram_id IS NULL
       OR NEW.proposed_at IS NULL
       OR NEW.proposed_at > statement_timestamp()
       OR NEW.retired_at IS NOT NULL
       OR NEW.retired_by IS NOT NULL
       OR NEW.retirement_reason IS NOT NULL THEN
        RAISE EXCEPTION 'New BingX destinations must begin pending two-person approval';
    END IF;

    SELECT network.network_family, network.key, network.chain_id,
           network.is_testnet, network.is_active
    INTO network_family, network_key, chain_id, network_is_testnet, network_is_active
    FROM supported_networks AS network
    WHERE network.id = NEW.network_id
    FOR UPDATE;
    SELECT token.symbol, CAST(token.kind AS VARCHAR), token.decimals,
           token.contract_address, token.is_active
    INTO token_symbol, token_kind, token_decimals, token_contract, token_is_active
    FROM supported_tokens AS token
    WHERE token.id = NEW.asset_token_id
      AND token.network_id = NEW.network_id
    FOR UPDATE;

    IF token_symbol IS DISTINCT FROM 'USDT'
       OR token_kind IS DISTINCT FROM 'trc20'
       OR token_decimals IS DISTINCT FROM 6 THEN
        RAISE EXCEPTION 'BingX destination must bind to USDT TRC-20';
    END IF;

    IF network_key = 'tron_shasta' THEN
        IF network_family IS DISTINCT FROM 'tron'
           OR chain_id IS NOT NULL
           OR network_is_testnet IS NOT TRUE
           OR network_is_active IS NOT TRUE
           OR token_is_active IS NOT TRUE
           OR token_contract IS NULL THEN
            RAISE EXCEPTION 'Shasta destination requires the existing active Shasta USDT identity';
        END IF;
    ELSIF network_key = 'tron_mainnet' THEN
        IF network_family IS DISTINCT FROM 'tron'
           OR chain_id IS NOT NULL
           OR network_is_testnet IS NOT FALSE
           OR network_is_active IS NOT FALSE
           OR token_is_active IS NOT FALSE
           OR token_contract IS DISTINCT FROM 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t' THEN
            RAISE EXCEPTION 'Mainnet destination requires the exact inactive USDT identity';
        END IF;
    ELSE
        RAISE EXCEPTION 'Only TRON Shasta and TRON Mainnet destinations are supported';
    END IF;
    RETURN NEW;
END;
$$;
"""

_PAYOUT_DESTINATION_APPROVAL_GUARD = """
CREATE OR REPLACE FUNCTION guard_fee_payout_destination_approval() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    destination_network_id integer;
    destination_token_id integer;
    destination_status text;
    expected_network text;
    approval_count integer;
    distinct_approvers integer;
    proposer_count integer;
    reviewer_count integer;
    pending_count integer;
BEGIN
    SELECT network_id, asset_token_id, status
    INTO destination_network_id, destination_token_id, destination_status
    FROM bingx_payout_destination_versions
    WHERE id = NEW.destination_version_id
    FOR UPDATE;
    IF NOT FOUND OR destination_status <> 'active' THEN
        RAISE EXCEPTION 'Payout destination is not active';
    END IF;

    SELECT key INTO expected_network
    FROM supported_networks
    WHERE id = destination_network_id
    FOR UPDATE;
    PERFORM 1 FROM supported_tokens
    WHERE id = destination_token_id AND network_id = destination_network_id
    FOR UPDATE;

    SELECT count(*) INTO pending_count
    FROM bingx_payout_destination_versions AS pending
    WHERE pending.exchange = 'bingx'
      AND pending.network_id = destination_network_id
      AND pending.asset_token_id = destination_token_id
      AND pending.status = 'pending_approval';
    IF pending_count <> 0 THEN
        RAISE EXCEPTION 'A pending BingX destination rotation blocks new payouts';
    END IF;

    SELECT count(*), count(DISTINCT approval.approver_telegram_id),
           count(*) FILTER (WHERE approval.approval_role = 'proposer'),
           count(*) FILTER (WHERE approval.approval_role = 'reviewer')
    INTO approval_count, distinct_approvers, proposer_count, reviewer_count
    FROM bingx_payout_destination_approvals AS approval
    WHERE approval.destination_version_id = NEW.destination_version_id
      AND approval.address_fingerprint = (
          SELECT destination.address_fingerprint
          FROM bingx_payout_destination_versions AS destination
          WHERE destination.id = NEW.destination_version_id
      )
      AND approval.confirmed_asset = 'USDT'
      AND approval.confirmed_network = expected_network
      AND approval.evidence_source = 'bingx_official_ui'
      AND approval.approved_at <= statement_timestamp()
      AND approval.expires_at > statement_timestamp()
      AND NOT EXISTS (
          SELECT 1
          FROM bingx_payout_destination_approval_events AS event
          WHERE event.approval_id = approval.id
      );
    IF approval_count <> 2
       OR distinct_approvers <> 2
       OR proposer_count <> 1
       OR reviewer_count <> 1 THEN
        RAISE EXCEPTION 'Payout destination lacks two current independent approvals';
    END IF;
    RETURN NEW;
END;
$$;
"""

_PAYOUT_ELIGIBILITY_GUARD = """
CREATE OR REPLACE FUNCTION guard_fee_payout_eligibility() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    assessment_status text;
    assessment_network_id integer;
    assessment_fee_token_id integer;
    assessment_fee_amount numeric;
    operation_status text;
    quote_status text;
    quote_network_id integer;
    quote_fee_token_id integer;
    quote_amount_usd numeric;
    quote_fee_amount numeric;
    quote_policy_version text;
    fee_symbol text;
    fee_decimals integer;
    fee_kind text;
    destination_status text;
    destination_network_family text;
    destination_network_key text;
    destination_chain_id integer;
    destination_is_testnet boolean;
    destination_network_active boolean;
    destination_symbol text;
    destination_decimals integer;
    destination_kind text;
    destination_contract text;
    destination_token_active boolean;
BEGIN
    SELECT assessment.status, assessment.network_id, assessment.fee_token_id,
           assessment.fee_amount, operation.status, transfer_quote.status,
           transfer_quote.network_id, transfer_quote.fee_token_id,
           transfer_quote.amount_usd, transfer_quote.platform_fee_amount,
           transfer_quote.policy_version, fee_token.symbol, fee_token.decimals,
           CAST(fee_token.kind AS VARCHAR)
    INTO assessment_status, assessment_network_id, assessment_fee_token_id,
         assessment_fee_amount, operation_status, quote_status,
         quote_network_id, quote_fee_token_id, quote_amount_usd, quote_fee_amount,
         quote_policy_version, fee_symbol, fee_decimals, fee_kind
    FROM fee_assessments AS assessment
    JOIN financial_operations AS operation ON operation.id = assessment.operation_id
    JOIN transfer_quotes AS transfer_quote ON transfer_quote.id = operation.quote_id
    JOIN supported_tokens AS fee_token
      ON fee_token.id = assessment.fee_token_id
     AND fee_token.network_id = assessment.network_id
    WHERE assessment.id = NEW.fee_assessment_id
    FOR UPDATE OF assessment, operation;

    IF NOT FOUND
       OR assessment_status <> 'accrued'
       OR operation_status <> 'succeeded'
       OR quote_status <> 'confirmed'
       OR assessment_network_id <> quote_network_id
       OR assessment_fee_token_id <> quote_fee_token_id
       OR quote_amount_usd < 40
       OR assessment_fee_amount <> 20
       OR quote_fee_amount <> 20
       OR fee_symbol <> 'USDT'
       OR fee_decimals <> 6
       OR fee_kind NOT IN ('erc20', 'trc20')
       OR quote_policy_version <> NEW.fee_policy_version
       OR quote_policy_version <> 'stage2.5.2-usdt20-min40-v1'
       OR NEW.amount_base_units <> 20000000 THEN
        RAISE EXCEPTION 'Fee payout does not satisfy the approved fee policy';
    END IF;

    SELECT destination.status, network.network_family, network.key,
           network.chain_id, network.is_testnet, network.is_active,
           token.symbol, token.decimals, CAST(token.kind AS VARCHAR),
           token.contract_address, token.is_active
    INTO destination_status, destination_network_family, destination_network_key,
         destination_chain_id, destination_is_testnet, destination_network_active,
         destination_symbol, destination_decimals, destination_kind,
         destination_contract, destination_token_active
    FROM bingx_payout_destination_versions AS destination
    JOIN supported_networks AS network ON network.id = destination.network_id
    JOIN supported_tokens AS token
      ON token.id = destination.asset_token_id
     AND token.network_id = destination.network_id
    WHERE destination.id = NEW.destination_version_id
    FOR UPDATE OF destination;

    IF NOT FOUND
       OR destination_status <> 'active'
       OR destination_network_family <> 'tron'
       OR destination_network_key <> 'tron_mainnet'
       OR destination_chain_id IS NOT NULL
       OR destination_is_testnet IS NOT FALSE
       OR destination_network_active IS NOT FALSE
       OR destination_symbol <> 'USDT'
       OR destination_decimals <> 6
       OR destination_kind <> 'trc20'
       OR destination_contract <> 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'
       OR destination_token_active IS NOT FALSE THEN
        RAISE EXCEPTION 'Payout destination must be approved inactive Mainnet USDT TRC-20';
    END IF;
    RETURN NEW;
END;
$$;
"""

_MAINNET_DESTINATION_GUARD = """
CREATE OR REPLACE FUNCTION guard_bingx_mainnet_payout_identity() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    network_active boolean;
    token_active boolean;
    network_key text;
    token_contract text;
BEGIN
    SELECT network.key, network.is_active, token.contract_address, token.is_active
    INTO network_key, network_active, token_contract, token_active
    FROM bingx_payout_destination_versions AS destination
    JOIN supported_networks AS network ON network.id = destination.network_id
    JOIN supported_tokens AS token
      ON token.id = destination.asset_token_id
     AND token.network_id = destination.network_id
    WHERE destination.id = NEW.destination_version_id;
    IF network_key IS DISTINCT FROM 'tron_mainnet'
       OR network_active IS NOT FALSE
       OR token_active IS NOT FALSE
       OR token_contract IS DISTINCT FROM 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t' THEN
        RAISE EXCEPTION 'Mainnet payout accounting requires the inactive official USDT identity';
    END IF;
    RETURN NEW;
END;
$$;
"""

_LEGACY_DESTINATION_INSERT_GUARD = """
CREATE OR REPLACE FUNCTION guard_bingx_payout_destination_insert() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    network_family text;
    network_key text;
    network_is_testnet boolean;
    network_is_active boolean;
    token_symbol text;
    token_kind text;
    token_decimals integer;
    token_is_active boolean;
BEGIN
    IF NEW.status <> 'pending_approval'
       OR NEW.exchange <> 'bingx'
       OR NEW.proposed_by_telegram_id IS NULL
       OR NEW.proposed_at IS NULL
       OR NEW.proposed_at > statement_timestamp()
       OR NEW.retired_at IS NOT NULL
       OR NEW.retired_by IS NOT NULL
       OR NEW.retirement_reason IS NOT NULL THEN
        RAISE EXCEPTION 'New BingX destinations must begin pending two-person approval';
    END IF;

    SELECT network.network_family, network.key, network.is_testnet, network.is_active
    INTO network_family, network_key, network_is_testnet, network_is_active
    FROM supported_networks AS network
    WHERE network.id = NEW.network_id
    FOR UPDATE;
    SELECT token.symbol, CAST(token.kind AS VARCHAR), token.decimals, token.is_active
    INTO token_symbol, token_kind, token_decimals, token_is_active
    FROM supported_tokens AS token
    WHERE token.id = NEW.asset_token_id
      AND token.network_id = NEW.network_id
    FOR UPDATE;

    IF network_family IS DISTINCT FROM 'tron'
       OR network_key IS DISTINCT FROM 'tron_shasta'
       OR network_is_testnet IS NOT TRUE
       OR network_is_active IS NOT TRUE
       OR token_symbol IS DISTINCT FROM 'USDT'
       OR token_kind IS DISTINCT FROM 'trc20'
       OR token_decimals IS DISTINCT FROM 6
       OR token_is_active IS NOT TRUE THEN
        RAISE EXCEPTION 'BingX destination must use active Shasta USDT TRC-20 metadata';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.drop_constraint(
        "ck_bingx_destination_approval_asset_network",
        "bingx_payout_destination_approvals",
        type_="check",
    )
    op.create_check_constraint(
        "ck_bingx_destination_approval_asset_network",
        "bingx_payout_destination_approvals",
        "confirmed_asset = 'USDT' "
        "AND confirmed_network IN ('tron_shasta', 'tron_mainnet')",
    )
    op.execute(_DESTINATION_VERSION_GUARD)
    op.execute(_DESTINATION_INSERT_GUARD)
    op.execute(_PAYOUT_DESTINATION_APPROVAL_GUARD)
    op.execute(_PAYOUT_ELIGIBILITY_GUARD)
    op.execute(_MAINNET_DESTINATION_GUARD)
    op.execute(
        """
        CREATE TRIGGER trg_fee_payout_mainnet_identity
        BEFORE INSERT ON fee_payouts
        FOR EACH ROW EXECUTE FUNCTION guard_bingx_mainnet_payout_identity();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM bingx_payout_destination_versions AS destination
                JOIN supported_networks AS network
                  ON network.id = destination.network_id
                WHERE network.key = 'tron_mainnet'
            ) OR EXISTS (
                SELECT 1
                FROM fee_payouts AS payout
                JOIN bingx_payout_destination_versions AS destination
                  ON destination.id = payout.destination_version_id
                JOIN supported_networks AS network
                  ON network.id = destination.network_id
                WHERE network.key = 'tron_mainnet'
            ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while Mainnet destination or payout history exists';
            END IF;
        END;
        $$;
        DROP TRIGGER trg_fee_payout_mainnet_identity ON fee_payouts;
        DROP FUNCTION guard_bingx_mainnet_payout_identity();
        """
    )
    op.drop_constraint(
        "ck_bingx_destination_approval_asset_network",
        "bingx_payout_destination_approvals",
        type_="check",
    )
    op.create_check_constraint(
        "ck_bingx_destination_approval_asset_network",
        "bingx_payout_destination_approvals",
        "confirmed_asset = 'USDT' AND confirmed_network = 'tron_shasta'",
    )
    op.execute(
        """
        DO $$
        DECLARE
            function_definition text;
        BEGIN
            function_definition := pg_get_functiondef(
                'guard_bingx_payout_destination_version()'::regprocedure
            );
            function_definition := replace(
                function_definition,
                'approval.confirmed_network = expected_network',
                'approval.confirmed_network = ''tron_shasta'''
            );
            EXECUTE function_definition;

            function_definition := pg_get_functiondef(
                'guard_fee_payout_destination_approval()'::regprocedure
            );
            function_definition := replace(
                function_definition,
                'approval.confirmed_network = expected_network',
                'approval.confirmed_network = ''tron_shasta'''
            );
            EXECUTE function_definition;

            function_definition := pg_get_functiondef(
                'guard_fee_payout_eligibility()'::regprocedure
            );
            function_definition := replace(
                function_definition,
                'destination_network_key <> ''tron_mainnet''',
                'destination_network_key <> ''tron_shasta'''
            );
            function_definition := replace(
                function_definition,
                'destination_is_testnet IS NOT FALSE',
                'destination_is_testnet IS NOT TRUE'
            );
            function_definition := replace(
                function_definition,
                'destination_network_active IS NOT FALSE',
                'destination_network_active IS NOT TRUE'
            );
            function_definition := replace(
                function_definition,
                'destination_contract <> ''TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t''',
                'destination_contract IS NULL'
            );
            function_definition := replace(
                function_definition,
                'destination_token_active IS NOT FALSE',
                'destination_token_active IS NOT TRUE'
            );
            EXECUTE function_definition;
        END;
        $$;
        """
    )
    op.execute(_LEGACY_DESTINATION_INSERT_GUARD)
