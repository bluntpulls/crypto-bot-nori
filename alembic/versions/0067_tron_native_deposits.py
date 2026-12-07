"""Enable durable native TRX deposit observations and evidenced reorg reversal.

Revision ID: 0067_tron_native_deposits
Revises: 0066_bsc_polygon_mainnet
"""

from __future__ import annotations

import re

import sqlalchemy as sa

from alembic import op

revision = "0067_tron_native_deposits"
down_revision = "0066_bsc_polygon_mainnet"
branch_labels = None
depends_on = None

_TRANSFER_TOPIC = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def _replace_function_fragment(
    function_name: str,
    pattern: str,
    replacement: str,
) -> None:
    definition = op.get_bind().execute(
        sa.text(
            "SELECT pg_get_functiondef("
            f"'public.{function_name}()'::regprocedure)"
        )
    ).scalar_one()
    updated, count = re.subn(pattern, replacement, definition, count=1)
    if count != 1:
        raise RuntimeError(
            f"Installed {function_name} function does not match the expected definition"
        )
    op.execute(updated)


def upgrade() -> None:
    bind = op.get_bind()
    network_id = bind.execute(
        sa.text(
            "SELECT id FROM supported_networks WHERE key = 'tron_mainnet' "
            "AND network_family = 'tron' AND chain_id IS NULL "
            "AND NOT is_testnet AND NOT is_active FOR UPDATE"
        )
    ).scalar_one_or_none()
    if network_id is None:
        raise RuntimeError("The inactive TRON Mainnet identity is missing or invalid")

    existing_native = bind.execute(
        sa.text(
            "SELECT id FROM supported_tokens "
            "WHERE network_id = :network_id AND symbol = 'TRX'"
        ),
        {"network_id": network_id},
    ).scalar_one_or_none()
    if existing_native is not None:
        raise RuntimeError("A TRON Mainnet TRX identity already exists; refusing to overwrite it")

    bind.execute(
        sa.text(
            "INSERT INTO supported_tokens "
            "(network_id, symbol, name, kind, contract_address, decimals, is_active) "
            "VALUES (:network_id, 'TRX', 'TRON', 'native', NULL, 6, FALSE)"
        ),
        {"network_id": network_id},
    )
    bind.execute(
        sa.text(
            "UPDATE supported_networks SET confirmations = 19 "
            "WHERE id = :network_id"
        ),
        {"network_id": network_id},
    )

    op.drop_constraint(
        "ck_tron_deposit_transfer_topic",
        "tron_deposit_observations",
        type_="check",
    )
    op.create_check_constraint(
        "ck_tron_deposit_transfer_topic",
        "tron_deposit_observations",
        f"event_topic IN ('native-transfer', '{_TRANSFER_TOPIC}')",
    )

    _replace_function_fragment(
        "guard_tron_deposit_observation",
        r"AND token\.symbol = 'USDT'\s+"
        r"AND token\.kind = 'trc20'\s+"
        r"AND token\.contract_address = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'\s+"
        r"AND token\.decimals = 6\s+"
        r"AND NOT token\.is_active",
        "AND NOT token.is_active\n"
        "              AND (\n"
        "                  (token.symbol = 'USDT' AND token.kind = 'trc20'\n"
        "                   AND token.contract_address = "
        "'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t' AND token.decimals = 6\n"
        f"                   AND NEW.token_contract_address = "
        f"'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t' AND NEW.event_topic = '{_TRANSFER_TOPIC}')\n"
        "                  OR (token.symbol = 'TRX' AND token.kind = 'native'\n"
        "                      AND token.contract_address IS NULL AND token.decimals = 6\n"
        "                      AND NEW.token_contract_address = 'native'\n"
        "                      AND NEW.event_topic = 'native-transfer')\n"
        "              )",
    )
    _replace_function_fragment(
        "guard_tron_deposit_journal",
        r"IF observation\.state <> 'MANUALLY_REVIEWED' OR NEW\.reversal_of_id IS NULL THEN\s+"
        r"RAISE EXCEPTION 'Deposit reversal requires an explicit manual review';",
        "IF (observation.state <> 'MANUALLY_REVIEWED' AND NOT (\n"
        "        observation.state = 'REORG_DETECTED'\n"
        "        AND observation.evidence_hash IS NOT NULL\n"
        "        AND EXISTS (\n"
        "            SELECT 1 FROM tron_deposit_audit_events AS audit\n"
        "            WHERE audit.observation_id = observation.id\n"
        "              AND audit.to_state = 'REORG_DETECTED'\n"
        "              AND audit.actor = 'tron-mainnet-observer'\n"
        "              AND audit.evidence_hash = observation.evidence_hash\n"
        "              AND audit.primary_provider_id IS NOT NULL\n"
        "              AND audit.secondary_provider_id IS NOT NULL\n"
        "              AND audit.primary_provider_id <> audit.secondary_provider_id\n"
        "        )\n"
        "    )) OR NEW.reversal_of_id IS NULL THEN\n"
        "        RAISE EXCEPTION 'Deposit reversal requires valid reorganization "
        "evidence or manual review';",
    )
    _replace_function_fragment(
        "guard_tron_deposit_observation",
        r"IF NEW\.state = 'CONFIRMED'\s+"
        r"AND \(NEW\.solidified_block_number < NEW\.block_number\s+"
        r"OR NOT NEW\.provider_agreement\s+"
        r"OR NEW\.evidence_hash IS NULL\s+"
        r"OR NEW\.confirmed_at IS NULL\) THEN",
        "IF NEW.state = 'CONFIRMED'\n"
        "       AND (NEW.solidified_block_number < NEW.block_number\n"
        "            OR NOT NEW.provider_agreement\n"
        "            OR NEW.evidence_hash IS NULL\n"
        "            OR NEW.confirmed_at IS NULL\n"
        "            OR NEW.confirmations < (\n"
        "                SELECT confirmations FROM supported_networks\n"
        "                WHERE id = NEW.network_id\n"
        "            )\n"
        "            OR (\n"
        "                SELECT confirmations FROM supported_networks\n"
        "                WHERE id = NEW.network_id\n"
        "            ) < 1) THEN",
    )


def downgrade() -> None:
    bind = op.get_bind()
    network_id = bind.execute(
        sa.text("SELECT id FROM supported_networks WHERE key = 'tron_mainnet'")
    ).scalar_one_or_none()
    if network_id is not None:
        in_use = bind.execute(
            sa.text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM tron_deposit_observations
                    WHERE token_id = (
                        SELECT id FROM supported_tokens
                        WHERE network_id = :network_id AND symbol = 'TRX'
                    )
                    UNION ALL
                    SELECT 1 FROM financial_accounts
                    WHERE asset_token_id = (
                        SELECT id FROM supported_tokens
                        WHERE network_id = :network_id AND symbol = 'TRX'
                    )
                    UNION ALL
                    SELECT 1 FROM transactions
                    WHERE token_id = (
                        SELECT id FROM supported_tokens
                        WHERE network_id = :network_id AND symbol = 'TRX'
                    )
                    UNION ALL
                    SELECT 1 FROM transfer_quotes
                    WHERE asset_token_id = (
                        SELECT id FROM supported_tokens
                        WHERE network_id = :network_id AND symbol = 'TRX'
                    )
                    UNION ALL
                    SELECT 1 FROM withdrawal_requests
                    WHERE token_id = (
                        SELECT id FROM supported_tokens
                        WHERE network_id = :network_id AND symbol = 'TRX'
                    )
                )
                """
            ),
            {"network_id": network_id},
        ).scalar_one()
        if in_use:
            raise RuntimeError(
                "Cannot remove the TRX identity while financial history refers to it"
            )

    _replace_function_fragment(
        "guard_tron_deposit_observation",
        r"IF NEW\.state = 'CONFIRMED'\s+"
        r"AND \(NEW\.solidified_block_number < NEW\.block_number\s+"
        r"OR NOT NEW\.provider_agreement\s+"
        r"OR NEW\.evidence_hash IS NULL\s+"
        r"OR NEW\.confirmed_at IS NULL\s+"
        r"OR NEW\.confirmations < \([\s\S]*?\)\s+"
        r"OR \([\s\S]*?\) < 1\) THEN",
        "IF NEW.state = 'CONFIRMED'\n"
        "       AND (NEW.solidified_block_number < NEW.block_number\n"
        "            OR NOT NEW.provider_agreement\n"
        "            OR NEW.evidence_hash IS NULL\n"
        "            OR NEW.confirmed_at IS NULL) THEN",
    )
    _replace_function_fragment(
        "guard_tron_deposit_journal",
        r"IF \(observation\.state <> 'MANUALLY_REVIEWED' AND NOT \([\s\S]*?"
        r"    \)\) OR NEW\.reversal_of_id IS NULL THEN\s+"
        r"RAISE EXCEPTION 'Deposit reversal requires valid reorganization "
        r"evidence or manual review';",
        "IF observation.state <> 'MANUALLY_REVIEWED' OR NEW.reversal_of_id IS NULL THEN\n"
        "        RAISE EXCEPTION 'Deposit reversal requires an explicit manual review';",
    )
    _replace_function_fragment(
        "guard_tron_deposit_observation",
        r"AND NOT token\.is_active\s+AND \(\s+"
        r"\(token\.symbol = 'USDT'[\s\S]*?"
        r"AND NEW\.event_topic = 'native-transfer'\)\s+\)",
        "AND token.symbol = 'USDT'\n"
        "              AND token.kind = 'trc20'\n"
        "              AND token.contract_address = "
        "'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'\n"
        "              AND token.decimals = 6\n"
        "              AND NOT token.is_active",
    )
    op.drop_constraint(
        "ck_tron_deposit_transfer_topic",
        "tron_deposit_observations",
        type_="check",
    )
    op.create_check_constraint(
        "ck_tron_deposit_transfer_topic",
        "tron_deposit_observations",
        f"event_topic = '{_TRANSFER_TOPIC}'",
    )
    if network_id is not None:
        bind.execute(
            sa.text(
                "DELETE FROM supported_tokens "
                "WHERE network_id = :network_id AND symbol = 'TRX'"
            ),
            {"network_id": network_id},
        )
        bind.execute(
            sa.text(
                "UPDATE supported_networks SET confirmations = 0 "
                "WHERE id = :network_id"
            ),
            {"network_id": network_id},
        )
