"""currencies: users.base_currency and exchange rates

Revision ID: d87584a7bb39
Revises: 09a60270aa18
Create Date: 2026-11-28 21:46:36.446823

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d87584a7bb39"
down_revision: str | Sequence[str] | None = "09a60270aa18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing users get COP through the server default.
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("base_currency", sa.String(length=3), server_default="COP", nullable=False)
        )

    # `rate` is an exact decimal stored as text (the app's DecimalString type); datetimes use
    # plain DateTime (the app's UTCDateTime stores naive UTC).
    op.create_table(
        "exchange_rates",
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("rate_date", sa.Date(), nullable=False),
        sa.Column("rate", sa.String(length=32), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("source IN ('manual', 'trm')", name=op.f("ck_exchange_rates_source")),
        sa.PrimaryKeyConstraint("currency", "rate_date", name=op.f("pk_exchange_rates")),
    )


def downgrade() -> None:
    op.drop_table("exchange_rates")

    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("base_currency")
