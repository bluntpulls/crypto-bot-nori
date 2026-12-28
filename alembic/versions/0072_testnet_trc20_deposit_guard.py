"""Allow validated TRON Shasta USDT deposits through the journal guard."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0072_testnet_trc20_deposit_guard"
down_revision = "0071_solana_withdrawal_reservations"
branch_labels = None
depends_on = None

_FUNCTION_TEMPLATE = """
CREATE OR REPLACE FUNCTION guard_testnet_deposit_journal() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    deposit_row deposits%ROWTYPE;
    transaction_row transactions%ROWTYPE;
    network_row supported_networks%ROWTYPE;
    token_row supported_tokens%ROWTYPE;
    wallet_row wallets%ROWTYPE;
    original financial_journals%ROWTYPE;
    address_matches boolean;
    user_is_active boolean;
    posting_count integer;
    clearing_count integer;
    wallet_count integer;
    clearing_amount numeric;
    wallet_amount numeric;
    mismatch boolean;
BEGIN
    IF OLD.status <> 'draft' OR NEW.status <> 'posted'
       OR NEW.journal_type NOT IN ('deposit', 'deposit_reversal') THEN
        RETURN NEW;
    END IF;
    IF NEW.deposit_id IS NULL
       OR NEW.deposit_observation_id IS NOT NULL
       OR NEW.operation_id IS NOT NULL
       OR NEW.settlement_id IS NOT NULL THEN
        RAISE EXCEPTION 'Testnet deposit journal source identity is invalid';
    END IF;

    SELECT * INTO deposit_row
    FROM deposits
    WHERE id = NEW.deposit_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Testnet deposit source is missing';
    END IF;
    SELECT * INTO transaction_row
    FROM transactions
    WHERE id = deposit_row.transaction_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Testnet deposit transaction is missing';
    END IF;
    SELECT * INTO network_row
    FROM supported_networks
    WHERE id = transaction_row.network_id
    FOR UPDATE;
    SELECT * INTO token_row
    FROM supported_tokens
    WHERE id = transaction_row.token_id
      AND network_id = transaction_row.network_id
    FOR UPDATE;
    SELECT * INTO wallet_row
    FROM wallets
    WHERE id = transaction_row.wallet_id
      AND user_id = transaction_row.user_id
    FOR UPDATE;
    SELECT EXISTS (
        SELECT 1
        FROM wallet_addresses
        WHERE wallet_id = transaction_row.wallet_id
          AND network_id = transaction_row.network_id
          AND address = transaction_row.to_address
    ) INTO address_matches;
    SELECT EXISTS (
        SELECT 1
        FROM users
        WHERE id = transaction_row.user_id
          AND status::text = 'active'
    ) INTO user_is_active;

    IF network_row.id IS NULL
       __NETWORK_VALIDATION__
       OR NOT network_row.is_active
       __NETWORK_FAMILY_VALIDATION__
       OR token_row.id IS NULL
       OR NOT token_row.is_active
       OR wallet_row.id IS NULL
       OR NOT wallet_row.is_active
       OR wallet_row.status <> 'active'
       OR wallet_row.wallet_type <> 'custodial'
       OR wallet_row.mode::text <> 'custodial'
       OR NOT user_is_active
       OR NOT address_matches
       OR transaction_row.direction::text <> 'deposit'
       OR transaction_row.status::text <> 'confirmed'
       OR transaction_row.tx_hash IS NULL
       OR transaction_row.block_number IS NULL
       OR transaction_row.block_hash IS NULL
       OR transaction_row.event_index < -1
       OR transaction_row.confirmations < network_row.confirmations
       OR transaction_row.amount <= 0
       OR transaction_row.amount >= 1e18
       OR transaction_row.amount * power(10::numeric, token_row.decimals)
          <> trunc(transaction_row.amount * power(10::numeric, token_row.decimals))
       OR upper(transaction_row.asset_symbol) <> upper(token_row.symbol) THEN
        RAISE EXCEPTION 'Testnet deposit does not satisfy its confirmed wallet identity';
    END IF;

    __ASSET_VALIDATION__

    IF NEW.journal_type = 'deposit' THEN
        IF deposit_row.ledger_state <> 'pending'
           OR NEW.reversal_of_id IS NOT NULL THEN
            RAISE EXCEPTION 'Testnet deposit journal requires a pending confirmed event';
        END IF;
        SELECT count(*),
            count(*) FILTER (
                WHERE postings.side = 'debit'
                  AND accounts.account_type = 'deposit_clearing'
                  AND accounts.wallet_id IS NULL
                  AND accounts.network_id = transaction_row.network_id
                  AND accounts.asset_token_id = transaction_row.token_id
            ),
            count(*) FILTER (
                WHERE postings.side = 'credit'
                  AND accounts.account_type = 'customer_wallet'
                  AND accounts.wallet_id = transaction_row.wallet_id
                  AND accounts.network_id = transaction_row.network_id
                  AND accounts.asset_token_id = transaction_row.token_id
            ),
            coalesce(sum(postings.amount) FILTER (
                WHERE postings.side = 'debit'
                  AND accounts.account_type = 'deposit_clearing'
            ), 0),
            coalesce(sum(postings.amount) FILTER (
                WHERE postings.side = 'credit'
                  AND accounts.account_type = 'customer_wallet'
            ), 0)
        INTO posting_count, clearing_count, wallet_count, clearing_amount, wallet_amount
        FROM financial_postings AS postings
        JOIN financial_accounts AS accounts ON accounts.id = postings.account_id
        WHERE postings.journal_id = NEW.id;
        IF posting_count <> 2
           OR clearing_count <> 1
           OR wallet_count <> 1
           OR clearing_amount <> wallet_amount
           OR wallet_amount <> transaction_row.amount
           OR EXISTS (
               SELECT 1
               FROM financial_postings AS postings
               JOIN financial_accounts AS accounts ON accounts.id = postings.account_id
               WHERE postings.journal_id = NEW.id
                 AND (accounts.network_id <> transaction_row.network_id
                      OR accounts.asset_token_id <> transaction_row.token_id)
           ) THEN
            RAISE EXCEPTION 'Testnet deposit postings do not exactly match the event';
        END IF;
        RETURN NEW;
    END IF;

    IF deposit_row.ledger_state <> 'credited' OR NEW.reversal_of_id IS NULL THEN
        RAISE EXCEPTION 'Testnet deposit reversal requires a credited event';
    END IF;
    SELECT * INTO original
    FROM financial_journals
    WHERE id = NEW.reversal_of_id
      AND deposit_id = NEW.deposit_id
      AND journal_type = 'deposit'
      AND status = 'posted'
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Testnet deposit reversal must reference its original journal';
    END IF;
    WITH expected AS (
        SELECT account_id,
               CASE side WHEN 'debit' THEN 'credit' ELSE 'debit' END AS side,
               sum(amount) AS amount
        FROM financial_postings
        WHERE journal_id = original.id
        GROUP BY account_id, CASE side WHEN 'debit' THEN 'credit' ELSE 'debit' END
    ),
    actual AS (
        SELECT account_id, side, sum(amount) AS amount
        FROM financial_postings
        WHERE journal_id = NEW.id
        GROUP BY account_id, side
    )
    SELECT EXISTS (
        SELECT 1
        FROM expected
        FULL OUTER JOIN actual USING (account_id, side)
        WHERE expected.amount IS DISTINCT FROM actual.amount
    ) INTO mismatch;
    IF mismatch THEN
        RAISE EXCEPTION 'Testnet deposit reversal must exactly compensate its journal';
    END IF;
    RETURN NEW;
END;
$$;
"""

_PREVIOUS_ASSET_VALIDATION = """
    IF token_row.kind::text = 'native' THEN
        IF upper(token_row.symbol) <> upper(network_row.native_symbol)
           OR deposit_row.contract_address IS NOT NULL THEN
            RAISE EXCEPTION 'Testnet native deposit identity is invalid';
        END IF;
    ELSIF token_row.kind::text = 'erc20' THEN
        IF network_row.network_family <> 'evm'
           OR token_row.contract_address IS NULL
           OR deposit_row.contract_address IS NULL
           OR lower(token_row.contract_address) <> lower(deposit_row.contract_address) THEN
            RAISE EXCEPTION 'Testnet token contract identity is invalid';
        END IF;
    ELSE
        RAISE EXCEPTION 'Testnet token standard cannot be credited';
    END IF;
"""

_EXTENDED_ASSET_VALIDATION = """
    IF token_row.kind::text = 'native' THEN
        IF upper(token_row.symbol) <> upper(network_row.native_symbol)
           OR deposit_row.contract_address IS NOT NULL THEN
            RAISE EXCEPTION 'Testnet native deposit identity is invalid';
        END IF;
    ELSIF token_row.kind::text = 'erc20' THEN
        IF network_row.network_family <> 'evm'
           OR token_row.contract_address IS NULL
           OR deposit_row.contract_address IS NULL
           OR lower(token_row.contract_address) <> lower(deposit_row.contract_address) THEN
            RAISE EXCEPTION 'Testnet token contract identity is invalid';
        END IF;
    ELSIF token_row.kind::text = 'trc20' THEN
        IF network_row.network_family <> 'tron'
           OR network_row.key <> 'tron_shasta'
           OR NOT network_row.is_testnet
           OR upper(token_row.symbol) <> 'USDT'
           OR token_row.decimals <> 6
           OR token_row.contract_address IS NULL
           OR deposit_row.contract_address IS NULL
           OR lower(token_row.contract_address) <> lower(deposit_row.contract_address) THEN
            RAISE EXCEPTION 'TRON Shasta USDT contract identity is invalid';
        END IF;
    ELSIF token_row.kind::text = 'spl' THEN
           IF network_row.key <> 'solana_mainnet'
              OR network_row.network_family <> 'solana'
              OR network_row.is_testnet
              OR upper(token_row.symbol) <> 'USDT'
              OR token_row.decimals <> 6
              OR token_row.contract_address IS NULL
              OR deposit_row.contract_address IS NULL
              OR token_row.contract_address <> deposit_row.contract_address THEN
               RAISE EXCEPTION 'Solana Mainnet USDT mint identity is invalid';
           END IF;
    ELSE
        RAISE EXCEPTION 'Testnet token standard cannot be credited';
    END IF;
"""

_EVM_MAINNET_NETWORK_VALIDATION = """
       OR NOT (
           network_row.is_testnet
           OR (
               network_row.network_family = 'evm'
               AND NOT network_row.is_testnet
               AND (
                   (network_row.key = 'ethereum_mainnet' AND network_row.chain_id = 1)
                   OR (network_row.key = 'bsc_mainnet' AND network_row.chain_id = 56)
                   OR (network_row.key = 'polygon_mainnet' AND network_row.chain_id = 137)
               )
           )
       )
"""

_SOLANA_MAINNET_NETWORK_VALIDATION = """
       OR NOT (
           network_row.is_testnet
           OR (
               network_row.network_family = 'evm'
               AND NOT network_row.is_testnet
               AND (
                   (network_row.key = 'ethereum_mainnet' AND network_row.chain_id = 1)
                   OR (network_row.key = 'bsc_mainnet' AND network_row.chain_id = 56)
                   OR (network_row.key = 'polygon_mainnet' AND network_row.chain_id = 137)
               )
           )
           OR (
               network_row.key = 'solana_mainnet'
               AND network_row.network_family = 'solana'
               AND NOT network_row.is_testnet
           )
       )
"""


def _guard_sql(
    asset_validation: str,
    network_validation: str,
    network_family_validation: str,
) -> str:
    return (
        _FUNCTION_TEMPLATE.replace("__ASSET_VALIDATION__", asset_validation)
        .replace("__NETWORK_VALIDATION__", network_validation)
        .replace(
            "__NETWORK_FAMILY_VALIDATION__",
            network_family_validation,
        )
    )


def upgrade() -> None:
    op.execute(
        _guard_sql(
            _EXTENDED_ASSET_VALIDATION,
            _SOLANA_MAINNET_NETWORK_VALIDATION,
            "OR network_row.network_family NOT IN ('evm', 'tron', 'solana')",
        )
    )


def downgrade() -> None:
    has_tron_deposits = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS ("
            "SELECT 1 FROM financial_journals AS journals "
            "JOIN deposits AS deposit ON deposit.id = journals.deposit_id "
            "JOIN transactions AS txn ON txn.id = deposit.transaction_id "
            "JOIN supported_networks AS network "
            "ON network.id = txn.network_id "
            "JOIN supported_tokens AS token "
            "ON token.id = txn.token_id "
            "AND token.network_id = txn.network_id "
            "WHERE ((network.key = 'tron_shasta' "
            "AND token.kind::text = 'trc20') "
            "OR (network.key = 'solana_mainnet' "
            "AND token.kind::text = 'spl')) "
            "AND journals.journal_type IN ('deposit', 'deposit_reversal')"
            ")"
        )
    ).scalar_one()
    if has_tron_deposits:
        raise RuntimeError(
            "Cannot remove token deposit support while affected deposit journals exist"
        )
    op.execute(
        _guard_sql(
            _PREVIOUS_ASSET_VALIDATION,
            _EVM_MAINNET_NETWORK_VALIDATION,
            "OR network_row.network_family NOT IN ('evm', 'tron', 'solana')",
        )
    )
