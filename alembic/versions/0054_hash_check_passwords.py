"""Hash stored payment-check passwords."""

from __future__ import annotations

import base64
import hashlib
import secrets

import sqlalchemy as sa

from alembic import op

revision = "0054_hash_check_passwords"
down_revision = "0053_scoped_wallet_creation"
branch_labels = None
depends_on = None

_ITERATIONS = 600_000
_SALT_BYTES = 16
_KEY_BYTES = 32


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        _ITERATIONS,
        dklen=_KEY_BYTES,
    )
    salt_text = base64.urlsafe_b64encode(salt).decode("ascii").rstrip("=")
    digest_text = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"pbkdf2_sha256${_ITERATIONS}${salt_text}${digest_text}"


def upgrade() -> None:
    op.alter_column(
        "payment_checks",
        "password",
        existing_type=sa.String(length=64),
        type_=sa.String(length=128),
        existing_nullable=True,
    )
    connection = op.get_bind()
    rows = list(
        connection.execute(
            sa.text(
                "SELECT id, password FROM payment_checks WHERE password IS NOT NULL"
            )
        ).mappings()
    )
    for row in rows:
        connection.execute(
            sa.text("UPDATE payment_checks SET password = :password WHERE id = :id"),
            {"id": row["id"], "password": _hash_password(row["password"])},
        )


def downgrade() -> None:
    raise RuntimeError("Hashed payment-check passwords cannot be restored to plaintext")
