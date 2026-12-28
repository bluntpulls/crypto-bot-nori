"""Serialize journal posting and posting insertion.

Revision ID: 0016_journal_serialization
Revises: 0015_treasury_settlements
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0016_journal_serialization"
down_revision = "0015_treasury_settlements"
branch_labels = None
depends_on = None


_JOURNAL_GUARD_UP = """
CREATE OR REPLACE FUNCTION guard_financial_journal() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    posting_count integer;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'financial journals cannot be deleted';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'draft' OR NEW.posted_at IS NOT NULL THEN
            RAISE EXCEPTION 'journals must be created as drafts';
        END IF;
        RETURN NEW;
    END IF;
    IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'posted financial journals are immutable';
    END IF;
    IF (to_jsonb(NEW) - 'status' - 'posted_at')
       IS DISTINCT FROM
       (to_jsonb(OLD) - 'status' - 'posted_at') THEN
        RAISE EXCEPTION 'financial journal identity is immutable';
    END IF;
    IF NEW.status = OLD.status THEN
        IF NEW.posted_at IS DISTINCT FROM OLD.posted_at THEN
            RAISE EXCEPTION 'journal posting timestamp is immutable';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.status <> 'posted' OR NEW.posted_at IS NULL THEN
        RAISE EXCEPTION 'journal may only transition from draft to posted';
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'journal posting requires READ COMMITTED isolation';
    END IF;
    SELECT count(*) INTO posting_count
    FROM financial_postings
    WHERE journal_id = NEW.id;
    IF posting_count < 2 THEN
        RAISE EXCEPTION 'posted journal requires at least two postings';
    END IF;
    IF EXISTS (
        SELECT accounts.network_id, accounts.asset_token_id
        FROM financial_postings AS postings
        JOIN financial_accounts AS accounts ON accounts.id = postings.account_id
        WHERE postings.journal_id = NEW.id
        GROUP BY accounts.network_id, accounts.asset_token_id
        HAVING
            sum(CASE WHEN postings.side = 'debit' THEN postings.amount ELSE 0 END)
            <>
            sum(CASE WHEN postings.side = 'credit' THEN postings.amount ELSE 0 END)
    ) THEN
        RAISE EXCEPTION 'journal postings must balance per network and asset';
    END IF;
    RETURN NEW;
END;
$$;
"""

_POSTING_GUARD_UP = """
CREATE OR REPLACE FUNCTION guard_financial_posting() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    journal_status text;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'financial postings are append-only';
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'journal posting requires READ COMMITTED isolation';
    END IF;
    SELECT status INTO journal_status
    FROM financial_journals
    WHERE id = NEW.journal_id
    FOR UPDATE;
    IF journal_status IS DISTINCT FROM 'draft' THEN
        RAISE EXCEPTION 'postings may only be added to draft journals';
    END IF;
    RETURN NEW;
END;
$$;
"""

_JOURNAL_GUARD_DOWN = """
CREATE OR REPLACE FUNCTION guard_financial_journal() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    posting_count integer;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'financial journals cannot be deleted';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'draft' OR NEW.posted_at IS NOT NULL THEN
            RAISE EXCEPTION 'journals must be created as drafts';
        END IF;
        RETURN NEW;
    END IF;
    IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'posted financial journals are immutable';
    END IF;
    IF (to_jsonb(NEW) - 'status' - 'posted_at')
       IS DISTINCT FROM
       (to_jsonb(OLD) - 'status' - 'posted_at') THEN
        RAISE EXCEPTION 'financial journal identity is immutable';
    END IF;
    IF NEW.status = OLD.status THEN
        IF NEW.posted_at IS DISTINCT FROM OLD.posted_at THEN
            RAISE EXCEPTION 'journal posting timestamp is immutable';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.status <> 'posted' OR NEW.posted_at IS NULL THEN
        RAISE EXCEPTION 'journal may only transition from draft to posted';
    END IF;
    SELECT count(*) INTO posting_count
    FROM financial_postings
    WHERE journal_id = NEW.id;
    IF posting_count < 2 THEN
        RAISE EXCEPTION 'posted journal requires at least two postings';
    END IF;
    IF EXISTS (
        SELECT accounts.network_id, accounts.asset_token_id
        FROM financial_postings AS postings
        JOIN financial_accounts AS accounts ON accounts.id = postings.account_id
        WHERE postings.journal_id = NEW.id
        GROUP BY accounts.network_id, accounts.asset_token_id
        HAVING
            sum(CASE WHEN postings.side = 'debit' THEN postings.amount ELSE 0 END)
            <>
            sum(CASE WHEN postings.side = 'credit' THEN postings.amount ELSE 0 END)
    ) THEN
        RAISE EXCEPTION 'journal postings must balance per network and asset';
    END IF;
    RETURN NEW;
END;
$$;
"""

_POSTING_GUARD_DOWN = """
CREATE OR REPLACE FUNCTION guard_financial_posting() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    journal_status text;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'financial postings are append-only';
    END IF;
    SELECT status INTO journal_status
    FROM financial_journals
    WHERE id = NEW.journal_id
    FOR KEY SHARE;
    IF journal_status IS DISTINCT FROM 'draft' THEN
        RAISE EXCEPTION 'postings may only be added to draft journals';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.execute(_JOURNAL_GUARD_UP)
    op.execute(_POSTING_GUARD_UP)


def downgrade() -> None:
    has_journals = op.get_bind().execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM financial_journals)")
    ).scalar()
    if has_journals:
        raise RuntimeError(
            "Cannot downgrade journal serialization while journal records exist"
        )
    op.execute(_POSTING_GUARD_DOWN)
    op.execute(_JOURNAL_GUARD_DOWN)
