"""loans

Revision ID: 3514ef070f4e
Revises: d3ad1be10511
Create Date: 2026-11-29 13:43:23.002679

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3514ef070f4e"
down_revision: str | Sequence[str] | None = "d3ad1be10511"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "loans",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("installment_amount", sa.BigInteger(), nullable=False),
        sa.Column("installments_total", sa.Integer(), nullable=False),
        sa.Column("first_due_on", sa.Date(), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("is_archived", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "installment_amount > 0", name=op.f("ck_loans_installment_amount_positive")
        ),
        sa.CheckConstraint(
            "installments_total BETWEEN 1 AND 600", name=op.f("ck_loans_installments_total")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_loans_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["categories.id"],
            name=op.f("fk_loans_category_id_categories"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_loans_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_loans")),
    )
    with op.batch_alter_table("loans", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_loans_account_id"), ["account_id"])
        batch_op.create_index(batch_op.f("ix_loans_user_id"), ["user_id"])
        batch_op.create_index(
            "uq_loans_active_category",
            ["category_id"],
            unique=True,
            sqlite_where=sa.text("is_archived = 0"),
        )


def downgrade() -> None:
    with op.batch_alter_table("loans", schema=None) as batch_op:
        batch_op.drop_index("uq_loans_active_category", sqlite_where=sa.text("is_archived = 0"))
        batch_op.drop_index(batch_op.f("ix_loans_user_id"))
        batch_op.drop_index(batch_op.f("ix_loans_account_id"))

    op.drop_table("loans")
